# Adopting the warm test loop in any repo

This guide sets up the kaocha-sublime warm test loop in a Clojure repo: one owned,
test-only JVM per project root, per checkout, that runs named test namespaces in
seconds. It works in plain checkouts and in git worktrees, with no user-level config.

## The babashka-first loop

From the project root, with the loop's `bin/` on `PATH`:

1. Pin the exact version in `.bb-version`, for example
   `printf '%s\n' '1.13.224' > .bb-version`.
2. To see what loads in babashka and why other namespaces fail to load, run
   `sublime-loop bb-census --root .` by hand.
3. Run `sublime-loop parity --yes-start-jvm`. Wait for `parity pass` before
   opting in. Parity stores verification for this checkout and environment.
4. Run `sublime-loop bb-opt-in shadow` to keep JVM answers and compare in the
   background. Run `sublime-loop bb-opt-in auto` to let verified namespaces
   use babashka. The command writes the mode to `.bb-first` and prints it.

For a missing or mismatched babashka, the pin refusal prints this Bash command
with your pinned version:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/babashka/babashka/master/install) --version 1.13.224 --dir ~/.local/share/kaocha-sublime/bb/1.13.224
```

Commit the pin and mode to share them. Keep `.dev-loop/` out of Git. The first
focused check in an opted-in checkout builds a missing census automatically.
Shadow builds it after returning the JVM answer. Auto builds it before routing
and still needs passing parity. If the build fails, the JVM answers and the loop
prints the manual census command, in `.dev-loop/bb/shadow.log` for shadow.

In auto mode,
`test-focus some.namespace-test` can start the JVM if the check needs it. Use
`test-focus --root . --runtime jvm some.namespace-test` for Kaocha plugins,
hooks, or CPU-heavy tests. See the [five rules and how to read the stats](../README.md#the-babashka-first-loop).

## The idle timer

A warm JVM stops by itself after 15 minutes with no check. It holds about 1 GB
(978 MB measured while idle), and the number of JVMs that fit limits how many
worktrees you can keep warm on a laptop. Every check restarts the timer at entry
and again when it ends. The idle timer never interrupts a running check.
`sublime-loop status` and `sublime-loop list` leave the timer alone.

Set `--idle-minutes N` when starting a new JVM with `warm-jvm --root DIR` or
`sublime-loop --root DIR up`. Use `--idle-minutes 0` to disable it.
`sublime-loop list` shows the idle time and time remaining, or that a check is in
flight. After an idle exit, `sublime-loop --root DIR status` shows `previous_exit`
until the next boot archives it. With an explicit root, `test-focus` reports why
the JVM stopped when it cold-starts.

## Metaspace recycling

The warm runner measures used Metaspace inside the focused check. At 300 MiB
by default, the reply signals retirement. A repeat finishes all its runs, and the
launcher uses the final run's measurement to decide whether to retire the JVM.
The next `test-focus --root DIR` reports the measured MiB and check
count in its COLD START message and under `previous_exit` in the JSON receipt.

Use `--recycle-metaspace-mib N` with `sublime-loop up`, `warm-jvm` or the
`test-focus` command that starts the JVM. Use 0 to disable recycling.
`sublime-loop ps` (also `list`) shows the threshold alongside the idle timer.

## The run limit

A warm JVM stops a single check that reaches 15 minutes, including time spent
scanning and reloading. Each run in a repeat has its own limit. The check reports
`stage: run-limit`, `cause: timeout`, and the targets it was running. The next
`test-focus` with an explicit root starts a fresh JVM and prints the reason.

Set `--max-check-minutes N` when starting the JVM. Use `--max-check-minutes 0`
to disable the run limit. With the default client wait, the launcher allows time
for the runner to report a run-limit exit. `--timeout SECONDS` sets the client's
wait budget independently.

Three commands do the work, all in this library's `bin/`:

| Command | What it does |
|---|---|
| `warm-jvm --root DIR [--idle-minutes N] [--max-check-minutes N]` | Starts (or confirms) the warm JVM for a project root. Same as `sublime-loop up`. |
| `warm-jvm --list` | Shows warm JVMs across roots. Same as `sublime-loop list`. |
| `warm-jvm --reap [--yes]` | Previews cleanup across roots. Add `--yes` to signal eligible JVMs. Same as `sublime-loop reap [--yes]`. |
| `test-focus NS...` | Runs the named test namespaces in that JVM. Starts or restarts the JVM if needed, with a loud `COLD START` line. |
| `sublime-loop` | The engine: `up`, `status`, `check NS...`, `down`, `list`, `reap`. |

Starting with `warm-jvm` requires `--root DIR`. Listing and reaping run across
roots without `--root`. In the default JVM mode, bare `test-focus` uses the
current directory if `.dev-loop/session.json` records a warm JVM there. Otherwise
it exits with code 2. Give `--root DIR` explicitly to allow a cold start. All
three commands accept `--help` or `-h` without contacting a JVM.

## 1. Prerequisites

- **Clojure CLI** (`clojure` on `PATH`). Check: `clojure -Sdescribe`.
- **Java 17+**.
- **Python 3** (the `sublime-loop` script). Standard library only.
- **`lsof`** (proves which process owns the nREPL port). Present on macOS and most Linux.
- **`clj-nrepl-eval`** on `PATH`. The loop sends every request through it. Check:
  `which clj-nrepl-eval`. If it is missing, install it the way the `clojure-nrepl`
  skill describes; `sublime-loop up` refuses to start without it.
- A **project root**: a directory with `deps.edn` (and usually `tests.edn` for Kaocha).
  A monorepo can have several roots; each gets its own JVM.

The project does **not** need Kaocha, nREPL or tools.namespace in its own `deps.edn`.
The library brings them.

## 2. Where the library lives

| Machine | Path |
|---|---|
| Laptop (skiff) | `~/src.local/kaocha-sublime` |
| Buster / Anvil (every seat, every Unix user) | `~/src/kaocha-sublime`, your own clone: `git clone https://github.com/realgenekim/kaocha-sublime ~/src/kaocha-sublime` (public repo; no shared path, because seats run as different users and cannot read each other's homes) |

Call the scripts by absolute path, or put `bin/` on your `PATH`:

```sh
KS=~/src.local/kaocha-sublime            # or ~/src/kaocha-sublime on Buster/Anvil
$KS/bin/warm-jvm --root .

# optional, in your shell profile
export PATH="$HOME/src.local/kaocha-sublime/bin:$PATH"
```

The JVM always loads the library from the checkout that holds the script you ran.
`sublime-loop` adds it to the JVM itself (see section 4), so you never write the
library's path into a repo.

## 3. Choose the aliases for each project root

The runner JVM is started as:

```text
clojure -Sdeps '<library alias>' -M<your aliases>:kaocha-sublime/library
```

with the project root as the working directory. `<your aliases>` must put on the
classpath everything your tests need: the `test` directory, test-only deps (ring-mock,
test.check, ...), and any JVM flags the tests expect (for example
`-Dguardrails.enabled=true`).

The fastest way to choose: copy the aliases your existing test command uses.
If `bin/kaocha` says `clojure -M:run-tests:dev:test`, use `--aliases :run-tests:dev:test`.
The `:main-opts` of those aliases do not matter; the library alias comes last and its
main wins.

Default when you pass no `--aliases`: `:test`, plus `:sublime` if the repo's
`deps.edn` defines a `:sublime` alias.

**Always pass the same `--aliases` for a root.** If `check` (or `test-focus`) is given
different aliases than the running JVM was started with, it refuses with
`runner or dependencies changed`, and `test-focus` restarts the JVM (a COLD START).

### Optional: a repo `:sublime` alias

Add one only when the tests need extras that no existing alias provides, for example
a `dev` source path. Copy and adjust:

```clojure
;; deps.edn, under :aliases
;; Extras for the kaocha-sublime warm test JVM. The library itself is injected by
;; sublime-loop; do not name its path here.
:sublime {:extra-paths ["dev"]
          :extra-deps {ring/ring-mock {:mvn/version "0.4.0"}}
          :jvm-opts ["-Dguardrails.enabled=true"]}
```

Then the default aliases (`:test:sublime`) pick it up, and you can omit `--aliases`.

### Examples

| Root | Aliases | Why |
|---|---|---|
| A small library | (none; default `:test`) | `:test` adds `test/` and test deps. |
| A monorepo app root such as `server2` | `--aliases :run-tests:dev:test` | Its test deps live in `:run-tests`, dev paths in `:dev`. |
| A root whose tests need `-D` flags | `--aliases :test:run-tests` | `:run-tests` carries the `:jvm-opts`. |

### Migrating an older `:sublime` alias

Older adopters have an alias such as:

```clojure
:sublime {:extra-paths ["dev"]
          :extra-deps {local/kaocha-sublime {:local/root "../kaocha-sublime"}
                       nrepl/nrepl {:mvn/version "1.3.1"}
                       org.clojure/tools.namespace {:mvn/version "1.5.0"}}
          :main-opts ["-m" "feedback"]}
```

It keeps working: the injected alias comes last, so its `local/kaocha-sublime`
coordinate (an absolute path) replaces the relative one, and its main replaces
`-m feedback`. A relative `:local/root` breaks in worktrees, which live at
`~/src.local/worktrees/<repo>/<name>/`, so remove it when you next edit the alias.
Keep only the project extras (`:extra-paths`, extra test deps, `:jvm-opts`).

## 4. How the library gets on the classpath

`sublime-loop` passes this to `clojure -Sdeps` (paths and versions come from the
script itself):

```clojure
{:aliases {:kaocha-sublime/library
           {:extra-deps {local/kaocha-sublime {:local/root "<absolute library path>"}
                         nrepl/nrepl {:mvn/version "1.3.1"}
                         org.clojure/tools.namespace {:mvn/version "1.5.0"}}
            :main-opts ["-m" "kaocha-sublime.runner"]}}}
```

The library's own `deps.edn` adds Clojure 1.12 and Kaocha 1.91.1392.

The path is the library checkout that holds the running script. The script fingerprints
that same checkout (`deps.edn`, `bin/sublime-loop`, `src/**/*.clj`). When any of those
files change, the next `check` refuses with `runner or dependencies changed`, and
`test-focus` restarts the JVM. The JVM therefore always runs the library code that the
receipt names.

## 5. Ignore the state directory

All state lives in `<root>/.dev-loop/` (session record, lock, receipts, boot log,
Kaocha run receipts). Add it to `.gitignore`. One line at the repo root covers every
project root below it:

```gitignore
# kaocha-sublime warm test JVM state (per project root)
.dev-loop/
```

## 6. First run

Start the JVM in the background at the beginning of a session, in the checkout you
are editing:

```sh
$KS/bin/warm-jvm --root server2 --aliases :run-tests:dev:test
```

It prints one JSON receipt and exits:

```json
{"root": "/abs/path/server2", "pid": 8792, "generation": "e793...", "role": "test-only",
 "port": 54660, "environment": "a9b6...", "aliases": ":run-tests:dev:test",
 "status": "ready", "schema": "dev-loop.v1", "wall_s": 6.08, "queue_s": 0.0,
 "wrapper_receipt": "/abs/path/server2/.dev-loop/result-<uuid>.json"}
```

- `status: ready` means the JVM is up and proved its identity over nREPL.
- `root` is the canonical project root. Check that it is the checkout you are editing.
- `generation` identifies this JVM. Every later receipt carries it.
- `environment` is the fingerprint of the repo's `deps.edn`/`tests.edn` and the library.
- Startup takes a few seconds once deps are in `~/.m2`. The first run in a new repo
  may download deps first.

`warm-jvm` is idempotent: a second call reuses the live JVM.

## 7. Focused checks

```sh
$KS/bin/test-focus --root server2 --aliases :run-tests:dev:test \
  server2.handlers.discover-star-tour-media-test
```

- Name test namespaces explicitly. Several are allowed, space- or comma-separated.
- Name one test var as `ns/var` to run only that test, alone or mixed with namespaces:
  `test-focus my.app.core-test/adds-two my.app.db-test`. The var's namespace (and its
  source dependencies) reload exactly as if you had named the namespace. A name that is
  not a test var is refused by name (`status: fail`, `stage: focus`,
  `error: "no such test var: ..."`) before anything runs, and costs no restart.
- Each check reloads the requested namespaces and their source dependencies (scanned
  in `src/` and `test/`), then runs exactly the named namespaces and vars through Kaocha.
- A reload makes the warm image match the files: after each namespace reloads, the vars
  its file used to define and no longer does (a deleted or moved `defn`, a deleted
  `deftest`) are unmapped, before the namespaces that depend on it reload. Calling a
  deleted function then fails warm exactly as it does cold, and a dependent that still
  `:refer`s it fails at `stage: reload`. Nothing is `remove-ns`'d: `defonce` state and every
  var the file still defines keep their identity. Vars without `:file` metadata (runtime
  `intern`, stubs) are kept. The receipt lists what was removed in `unmapped`, each
  `{"ns", "var", "at"}` (`at` is where the file used to define it).
- A reload that leaves the image unlike the files fails at `stage: stale-image`, never
  `pass`, and the JVM stays warm (`jvm-usable: true`). Two cases: a namespace whose `ns`
  form `:refer`s a name it used to define itself (the move case: Clojure prints
  `REJECTED: attempt to replace interned var ...`, keeps the old var, and the namespace's
  code still calls the old body), and a namespace that still maps a var its home's file
  no longer defines (a `:refer :all`/`:use` inside the closure, or any referrer outside
  it). Each such mapping is one `failures` entry with `kind: stale`, `test` = `ns/name`,
  `at` and a `message` that names the repair. The receipt's `stale` map carries the
  details (section 9). Clojure's own REJECTED line still reaches stderr and is attached to
  the entry.

  ```text
  STALE pdfreader.core/render-page  src/pdfreader/core.clj:1
    message:  pdfreader.core's ns form refers render-page from pdfreader.render, but pdfreader.core interned render-page itself, so Clojure kept that var (Clojure: REJECTED, you must ns-unmap first) and the code compiled against it still calls the old definition, which the file no longer has (was at src/pdfreader/core.clj:214). Repair: test-focus --repair-stale, or run the cold gate.
  ```

  In the move case the reload has already unmapped the old definition, so simply running
  the check again also repairs it: the next reload's `:refer` takes and the namespace's
  code is recompiled against the moved var.
  `--repair-stale` (or `:kaocha-sublime/repair-stale true` in `tests.edn`) repairs what lies
  inside the check's reload closure: it `ns-unmap`s the stale mappings, reloads those
  namespaces again in dependency order and checks again; the check goes on only when the
  re-check is clean, and `stale.repaired` lists each repair. A referrer outside the closure
  is never reloaded by repair: name it in the check (it then reloads, and fails at
  `stage: reload` exactly as a cold JVM would if it still refers a deleted name), or run
  the cold gate. Repair is off by default. A definition that was removed and that nothing
  maps is only a warning line: `test-focus: unmapped 1 definition(s) the files no longer
  have: ...`.
- stdout is exactly one JSON receipt. Exit code: `0` pass, `1` fail/stale/tainted, or
  failed (the warm JVM did not start), `2` unknown.
- A failing receipt carries `failures`: one entry per failing or erroring assertion, in
  run order, at most 10 (the rest are counted in `failures-omitted`). Blank fields are
  left out:

  | Field | Content |
  |---|---|
  | `kind` | `fail`, `error` (uncaught exception) or `load` |
  | `test` | the test var, `ns/name` |
  | `at`, `file`, `line` | `file:line` relative to the root, and its parts |
  | `message` | the assertion message (`(is ... "msg")`), or Kaocha's reason (for example a test with no assertions) |
  | `context` | the `testing` strings, outer to inner, joined with ` > ` |
  | `expr` | the asserted form |
  | `expected`, `actual` | the values as `pr-str`, cut at 600 characters (an `=` assertion shows the two evaluated sides; an error shows class, message, `ex-data`, causes and the first frame in your code) |
  | `output` | the test's captured stdout and stderr, last 2 KB |

  ```json
  {"kind": "fail", "test": "demo.core-test/adds-wrong",
   "at": "test/demo/core_test.clj:12", "file": "test/demo/core_test.clj", "line": 12,
   "message": "maps should match", "context": "small numbers",
   "expr": "(= {:a 1, :b [1 2 3]} {:a 1, :b [1 2 4]})",
   "expected": "{:a 1, :b [1 2 3]}", "actual": "{:a 1, :b [1 2 4]}",
   "output": "timing: 42 ms\nwarn: on stderr\n"}
  ```

  `println` in a test is a fine way to see a value: it arrives in `output`.
- After the JSON line, a check prints a readable block on stderr: the load line (below),
  then for a failed check one stanza per failure, so a plain terminal run needs no `jq`:

  ```text
  test-focus: load 3.1 on 8 cpus (0.39/core), 3.4 at end; slowest demo.core-test/throws 12.0 ms
  test-focus: FAIL -- 4 tests, 1 fail, 1 error

  FAIL demo.core-test/adds-wrong  test/demo/core_test.clj:12
    message:  maps should match
    context:  small numbers
    expr:     (= {:a 1, :b [1 2 3]} {:a 1, :b [1 2 4]})
    expected: {:a 1, :b [1 2 3]}
    actual:   {:a 1, :b [1 2 4]}
    output:   (last 2 of 2 lines)
      | timing: 42 ms
      | warn: on stderr
  ```

  Parse stdout; never parse the stderr block.
- `--root` resolves the same from anywhere in the checkout: as given (against the working
  directory), else against the git toplevel. `--root server2` works from the top, from
  inside `server2/` and from a sibling. A root that resolves nowhere is refused with exit 2,
  the paths tried, and no JVM started (never a COLD START).
- The JVM uses the suites and plugins configured in `tests.edn`, including
  `kaocha.plugin/hooks` when enabled. Tests admitted by multiple suites run in
  each suite. The JSON and EDN receipts list matching suite IDs for each target
  in `probe-target-suites` and suites with no selected tests in
  `probe-skipped-suites`. If no suite admits a target, the check names it and
  returns `unknown` unless the run failed.
- The first check in a fresh JVM loads Kaocha and your code (10-20 s). Later checks
  take seconds.
- Every check records the machine it ran on and its slowest tests. The receipt carries
  `load_1m`, `cpus` and `per_core` (the 1-minute load at the start of the check),
  `load_1m_end`, and `slowest`: the 5 slowest test vars that ran, slowest first, each
  `{"test", "ms", "outcome"}` (`--slowest N`, 0-50, changes how many). The stderr block
  always starts with one line:

  ```text
  test-focus: load 11.88 on 8 cpus (1.49/core), 11.88 at end; slowest demo.core-test/adds 43.8 ms
  ```

  Above 1.5 per core the line adds `[busy: timings measure the machine]`.
- `--repeat N` (1-50) runs the same selection N times in the warm JVM, to surface a flake or
  to show one is gone: `test-focus --repeat 10 my.app.core-test/flaky-one`. Only the first
  run reloads the dependency closure; a later run reloads again only when source files
  changed since that reload. (The probe always reloads the named test namespaces
  themselves, so `defonce` state in a test namespace starts fresh each run; state in
  source namespaces carries over.) Kaocha's randomize plugin, when enabled, picks a new
  order each run. The receipt gains `repeat`: `requested`, `runs`, `verdict`
  (`stable-pass`, `stable-fail`, `flaky`, or `incomplete` when a run produced no test
  results, such as a reload error, and the repeat stopped), counts of `flaky`,
  `stable_fail` and `stable_pass` tests, `tally` (one row per test: `runs`, `pass`,
  `fail`, `error`, `verdict`; flaky rows first) and `per_run` (`status`, `reloaded`,
  counts). `status` is `pass` only for `stable-pass`, and `stale` when files changed
  during the repeat. The other top-level fields (`counts`, `failures`, `path`, `slowest`)
  describe the first run that did not pass, else the last run.

  ```text
  test-focus: REPEAT 5 of 5 runs -- flaky (1 flaky, 0 stable-fail, 1 stable-pass)
    flaky       demo.core-test/wobbly  3/5 pass
  ```
- `--perf` runs only the test vars tagged `^:perf` (the convention in
  [section 14](#split-wall-clock-tests-out-of-the-commit-gate)), in the named namespaces
  or vars, or in every test namespace of the default suite when none is named:
  `test-focus --perf`, `test-focus --perf my.app.render-test`. It un-skips `:perf` even
  when `tests.edn` has `:skip-meta [:perf]`, never fails fast, prints the load average
  before the run starts, and lists every timing test. The receipt gains `perf-selected`
  (the vars chosen) and `perf-tests` (each `{"test", "ms", "outcome"}`, in run order). A
  selection with no `^:perf` var is refused (`stage: focus`,
  `error: "no ^:perf test vars in: ..."`) and the JVM stays warm.

  ```text
  test-focus: --perf; load averages 12.49 13.53 23.66 on 8 cpus, before the run
  test-focus: load 12.49 on 8 cpus (1.56/core), 15.66 at end [busy: timings measure the machine]; slowest demo.core-test/sleepy-under-budget 196.8 ms
  test-focus: PERF -- 3 timing tests
         129.9 ms  pass    demo.other-test/other-timing
          76.6 ms  pass    demo.core-test/big-sum-under-budget
         196.8 ms  pass    demo.core-test/sleepy-under-budget
  ```

  `--repeat` and `--perf` combine: `test-focus --perf --repeat 3 my.app.render-test`.

- Every check watches for background work a test leaves running when it returns (the
  `kaocha.plugin.leak-detection` plugin, on leaf tests, `:each` fixtures inside the window,
  no waiting). A leak never changes the verdict by default; it is reported in `leaks` and in
  a stderr block on every check that has one, pass or fail:

  ```text
  test-focus: LEAKS 1 -- background work still running when a test returned
    LEAK demo.race-test/a-leaker  send-off: 1 in flight of 1 submitted
      running: clojure-agent-send-off-pool-0 at demo.race-test/fn--13625/fn--13626 (race_test.clj:11)

  FAIL demo.race-test/b-victim  test/demo/race_test.clj:17
    message:  the previous image stays up
    expected: :clean
    actual:   :leaked
    leak:     possibly by demo.race-test/a-leaker (1 task(s) still in flight when this test started)
  ```

  A leak is a pool task the test submitted that is still active or queued while a pool
  worker runs task code, or a thread born during the test and alive at its return. Idle pool
  workers, threads named like lazily started JVM/Swing singletons (`AWT-`, `TimerQueue`,
  `Java2D`, ...; extend with `:kaocha.plugin.leak-detection/allow-threads ["^my-pool-"]` in
  `tests.edn`, counted in `allowed`) and tests tagged `^:kaocha.leak/allow` (counted in
  `leaks-allowed`) are not charged. `--fail-on-leak` (or
  `:kaocha.plugin.leak-detection/fail-on-leak true` in `tests.edn`) adds exactly one failure to
  each leaking test. Not seen: virtual threads, work queued on a project's own long-lived
  executor, `invokeLater` on the Swing EDT.

The red-green loop: write the failing test, `test-focus` (expect `fail`, exit 1),
make it pass, `test-focus` (expect `pass`, exit 0).

A focused check is an inner-loop signal, not a gate. Every receipt says
`verification_complete: false`. Run the repo's full suite before you call work done.

## 8. COLD START

`test-focus` prints this on stderr when it must boot or restart the JVM:

```text
test-focus: COLD START -- no warm JVM for this root; starting the warm JVM (sublime-loop up)
```

| Reason | Expected when |
|---|---|
| `no warm JVM for this root` | First check of a session, or after `down`. Once per session is normal. |
| `previous warm JVM recycled at … MiB metaspace after … checks` | The previous JVM reached its metaspace threshold after a check. |
| `warm JVM tainted` | A previous check did not finish cleanly. |
| `dependencies, runner or aliases changed` | You changed what `deps.edn`/`tests.edn` say about the runner (`:deps`, `:paths`, another top-level key, or a used alias), pulled a library change, or passed different `--aliases`. Comments, whitespace, key order and unused aliases do not count. |

Two things are never a COLD START:

- **UNVERIFIED** — the warm JVM is alive and owns its port but did not answer nREPL in
  time, which happens on a heavily loaded machine. `test-focus` prints
  `test-focus: UNVERIFIED -- ...`, prints the `unverified` receipt and exits 2. It does not
  start a second JVM. Retry when the load drops.
- **A reload error** (a syntax error, an unresolved symbol) — the check fails at
  `stage: reload` and the JVM stays warm. Fix the file and run the check again.

More than one COLD START per session, without one of these causes, means the loop is
paying JVM startup on every check. Find out why.

## 9. Reading receipts

Every command prints one `dev-loop.v1` JSON receipt and also writes it to
`.dev-loop/result-<uuid>.json` and `.dev-loop/last-result.json`.

| `status` | Meaning | What to do |
|---|---|---|
| `ready` | JVM is up and attested. | Run checks. |
| `pass` | Every requested test ran and passed. | Continue. |
| `fail` | A test failed, or reload/compile failed, or the reloaded image does not match the files (`stage` says which: `dependency-scan`, `reload`, `stale-image`, `probe`). | Read `error` and the Kaocha receipt at `path`; for `stale-image`, `failures` and `stale`. |
| `stale` | Source files changed while the check ran. | Run the check again. |
| `tainted` | A check did not reach a terminal result; the JVM may be half-loaded. | `sublime-loop down`, then `warm-jvm` (or just run `test-focus`). |
| `stopped` | `down` worked, or a stale session record was archived. | — |
| `unverified` | The JVM process is alive and owns its port, but no nREPL answer arrived in time (machine under load). Not ready, not gone. | Retry later. `evidence` has the pid, port, attempts and load. To replace it: `down`, then `up`. |
| `failed` | `stage: boot`: the launcher exited before the JVM started (`cause`: `classpath`, `killed` or `exited`). Certain, not a guess. | Read `error_detail` (also on stderr) and `error_context`; the whole log is `boot_log`. Fix the cause; do not retry blindly. |
| `unknown` | Lock timeout (`stage: lock`, wait in `queue_s` seconds), an unexpected loop error, or a boot that exceeded its load-scaled allowance (`stage: boot`, `cause: timeout`). | Read `error`. For a boot timeout, the receipt includes the allowance and load in `boot_budget`, plus `boot_log`, `boot_log_bytes` and `boot_log_last_line`. |

Useful fields in a check receipt: `counts` (tests, assertions, pass, fail, error,
skipped-by-focus), `failures` and `failures-omitted` (see section 7), `wall_s` (time for
this check), `reload-targets` (namespaces reloaded), `path` (Kaocha run receipt, EDN),
`checks` (the targets you named), `not-loaded-namespaces` (count of test namespaces outside the request, also shown on
stderr when positive. A focused check skips these namespaces before load. The cold
gate still loads them), `outside-scope-load-errors` (unnamed test files whose `ns` form
cannot be read: skipped and named, with a stderr line; the cold suite will fail on them),
`runner` (`commit`, `dirty` for any uncommitted change in the kaocha-sublime checkout,
`dirty_code` for changes under `bin/`, `src/`, `deps.edn` or `tests.edn` only), `unmapped` (vars the reload removed because their file no
longer defines them; section 7), `stale` (below), `leaks` / `leak-count` / `leaks-omitted` /
`leaks-allowed` (tests that returned with background work still running: each `test`,
`pools` `{"send-off": {"submitted", "in-flight"}}`, `threads` and `new-threads` with `name`,
`state`, `at`, and `allowed`), `leak-checked` and `leak-check-ms` (how many tests were
watched and what watching cost), `contaminated-by` / `contaminated-in-flight` on a
`failures` entry (a test that started while a leaker's work was still running),
`generation`, `load_1m` / `cpus` / `per_core` (load at the
start) and `load_1m_end`, `slowest` (the N slowest test vars with `ms`), and with the
matching option `repeat` (`--repeat`) or `perf-selected` / `perf-tests` (`--perf`); see
section 7. A `fail` with `stage: focus` means a named test var does not exist, or (`--perf`)
that the selection has no `^:perf` var; the JVM stays warm. Read a timing beside its
`per_core`: above about 1.5 it measures the machine, not the code.

A `fail` with `stage: reload` means a namespace did not load. Nothing ran, and the check
is never a `pass`. The receipt carries:

| Field | Content |
|---|---|
| `reload-failure` | `namespace`, `at` (`file:line`), `file`, `line`, `column`, `phase` (`read-source`, `compile-syntax-check`, `macroexpansion`, `execution`), `message`, `class` |
| `failures` | one entry with `kind: load`, `test` = the namespace, `at`, `message` (so the stderr block shows it) |
| `not-reloaded` | the failed namespace and the ones after it: they keep their previous code until the next check |
| `jvm-usable` | `true` unless the error says the JVM itself is in trouble (for example `OutOfMemoryError`); only then is the runner tainted |

A `fail` with `stage: stale-image` ran nothing; the JVM stays warm. Every check that
reloaded carries `stale`, with only the keys that have content:

| Field | Content |
|---|---|
| `refers` | declared refers that did not take: `ns`, `sym`, `class` (`refused`, `old-var`, `missing`), `lib`, `home`, `actual`, `expected`, `defined-at` (where the old definition was), `clojure-said` (Clojure's REJECTED line) |
| `referrers` | namespaces mapping a var its home's file no longer defines: `ns`, `sym`, `refers`, `home`, `in-closure?` |
| `defs` | definitions the files no longer have: `ns`, `var`, `at`, `unmapped` (`true`: removed by the reload; `false`: kept because another file defined it) |
| `dynamic` | interned vars with no `:file` (runtime `intern`, stubs) the reload did not redefine: counted, never removed |
| `rejected`, `reload-warnings` | Clojure's REJECTED and `WARNING: ... already refers to` lines from the reload |
| `repaired`, `repair-ms` | with `--repair-stale`: each repair (`ns`, `var`, `was`, `now`) and its cost |
| `check-ms` | time spent recording, unmapping and checking, outside `require` itself |

An `unverified` receipt carries `evidence`: `pid`, `port`, `generation`, `attempts` (each
with `elapsed_s` and `detail`), `budget` (`timeout_s`, `attempts`, `backoff_s`), `load_1m`,
`cpus` and `per_core`. The probe waits 5 s times (1 + load per core), at most 20 s, for at
most 3 attempts.

## 10. Troubleshooting

- **`runner busy for 480 seconds`** — another command holds `.dev-loop/lock` for this
  root. A queued command can wait up to eight minutes for the lock, including the
  longest startup allowance plus 30 seconds. Wait for the owner to finish and leave
  the lock in place. The timed-out command writes its own receipt and leaves
  `last-result.json` to the lock owner.
- **`test process tainted`** — `sublime-loop --root R down`, then start again.
  `test-focus` does this automatically.
- **`runner or dependencies changed`** — what `deps.edn`/`tests.edn` say about the runner,
  the library, or the aliases changed. `down` then `up`; `test-focus` does this
  automatically. A comment or whitespace edit does not cause it (a `deps.edn` that does not
  read as EDN is compared byte for byte).
- **`status: unverified`** — see section 9. The JVM is probably busy, not dead. Do not
  start another one; retry, or `down` then `up` if it stays unresponsive when the machine
  is quiet.
- **Stale session record** — if the JVM died, the next command archives
  `session.json` to `session.stale-<pid>-<UTC>.json` and reports `stale_record`.
  `up` then starts fresh. A process that is not proven to be this loop's JVM is never
  signalled.
- **JVMs remain after their worktree is removed** — run `warm-jvm --list` from
  any directory. The receipt shows each runner's PID, root, generation, age, RSS
  in KiB, idle evidence, and disposition. Owner information appears when recorded
  for that generation. Orphans without a matching record show no owner.
  `warm-jvm --reap` previews the cleanup. Add `--yes` to send SIGTERM and, after 10 seconds, SIGKILL to eligible
  JVMs that still match the process identity. Each action reports estimated RSS freed.
  Eligible dispositions are `orphan-root-gone`, `orphan-superseded`, and
  `idle-past-ttl`. An existing root needs its state lock before cleanup can
  proceed. A runner without a session is shown as `booting` during the startup
  allowance plus 60 seconds or while the root lock is held. Reap skips it.
  Busy locks are skipped. Reap returns exit 2 when a signal or exit
  cannot be confirmed. The owner is for display. A runner without an idle-timeout
  marker or check lock can qualify through a missing root or superseded session.
- **The runner retired between checks** — see [The idle timer](#the-idle-timer).
- **`status: failed` (stage boot)** — the receipt's
  `error_detail` names the line that matters; the whole log is `<root>/.dev-loop/boot.log`.
  Common causes: an alias that does not exist, a dep that does not resolve (check with
  `clojure -Spath -M<aliases>` in the root), a `:local/root` that does not exist in this
  checkout, or a slow first deps download (run `clojure -P -M<aliases>` once, then retry).
- **`startup exceeded`** — startup gets 90 seconds times one plus the highest sampled
  1-minute load per CPU core, up to 450 seconds. The runner samples at spawn and about
  every five seconds during boot. An unavailable sample counts as one per core.
  Read `boot_budget` for the seconds allowed and the load at the start and end.
  Use the byte count and last line to see how far startup got in `boot_log`.
  `boot_session_error` records a session JSON decode error if the final read failed.
  If `boot_group_may_be_running` is true, the launcher did not exit during cleanup.
  `check --timeout` controls the check's wait for a run receipt.
- **`install clj-nrepl-eval`** — see Prerequisites.
- **A test passes in the full suite but fails in a focused check** (or the reverse) —
  the test probably depends on another namespace's side effects or on JVM flags. Check
  that `--aliases` matches the suite's command.

## 11. Worktrees

Each worktree gets its own JVM. Run `warm-jvm --root .` inside the worktree you are editing.

Why: the JVM reloads source from its own project root. A JVM started in another
checkout runs that checkout's code, so its green says nothing about your edits. The
session record stores the canonical `root`, and every request checks it.

Worktrees work without setup because no repo alias names the library's path. A
worktree's own relative `:local/root` deps (for example `../postgres` inside a
monorepo) still resolve, because they point inside the same checkout.

## 12. Stopping

```sh
$KS/bin/sublime-loop --root server2 down
```

Stop the JVM at the end of a session and before you delete a worktree. Each JVM uses
up to 512 MB of heap.

## 13. Delegating to agents

When a coordinating session (the "main loop") hands test-backed work to agents, the warm JVM is shared infrastructure. These rules keep a batch to one COLD START per root. Repo-specific details (roots, aliases, gate commands) belong in each repo's own agent brief, which should point here rather than copy this section.

1. **The coordinator owns the warm JVM.** Before dispatch it pulls kaocha-sublime and runs `warm-jvm --root <root> --aliases <aliases>` (inside the agent's worktree when there is one; see section 11), and names the root and aliases in each agent's prompt. That is the one COLD START per root.
2. **Agents run only `test-focus`.** Never `warm-jvm`, `sublime-loop up`/`down`, `bin/kaocha`, or a cold `clojure -M:test`.
3. **Write each new file in one complete save** (ns form, requires, first test), and create all new files before the first check. A half-written namespace fails at `stage: reload`; fix it and rerun. It is not a reason to restart.
4. **`UNVERIFIED` is not permission to restart.** Wait and rerun `test-focus`.
5. **No dependency, path or alias change mid-batch.** Such a change correctly forces a COLD START. An agent that needs one stops and reports it; the coordinator makes the change before the next batch.
6. **Never upgrade kaocha-sublime itself while agents are running.** The fingerprint covers the runner, so a runner change restarts every warm JVM on the machine that uses it on its next check, in every repo. Pull upgrades between batches, and tell other active seats on the same machine.
7. **Stop testing on `status: failed` at stage boot or any `unknown` status.** Report `error_detail` for a failed boot, the load-scaled allowance and boot log fields for `startup exceeded`, or `error` for other unknowns. The full boot log is `<root>/.dev-loop/boot.log`.
8. **Every agent reports each COLD START with its receipt `error` text** (`grep -h '"error"' <root>/.dev-loop/result-*.json | sort | uniq -c`). The agent's budget is zero; the coordinator's is one per root.
9. **Per-var focus (`ns/var`) while iterating;** name the namespaces for the final check. The full-suite gate belongs to the coordinator (sequential, in the background) or CI, never to an agent.
10. **The coordinator runs `sublime-loop down` at the end** and confirms the PID is gone.

## 14. Pitfalls and recipes

Field-tested on a Clojure/Swing app over one day: about 15 agents, one warm JVM, a laptop often at load 40-120. Each item is a problem that cost real time, with the fix to copy.

### Test-only JVM flags belong in the alias the warm JVM uses

If tests touch user state (a session file, a log under `$HOME`), redirect it with a JVM property set in the test alias, and add a test that fails if the test JVM points at the real path. Tests that drive the app's real load path will otherwise overwrite the user's files.

```clojure
;; deps.edn
:test {:extra-paths ["test"]
       :jvm-opts ["-Dmyapp.state-file=/tmp/myapp-test-state.edn"]}
```

### Background work must not outlive its test

A test that waits until a stubbed render was *called* can end while the future that called it is still finishing. Under load the leftover work lands inside the next test, which fails on code it never touched. Resetting app state between tests does not help if it also resets the counter the leftover work checks. Drain in-flight work in an `:each` fixture, and wait on conditions with long deadlines instead of sleeping:

```clojure
(defn- drain-background-work []
  (let [deadline (+ (System/currentTimeMillis) 30000)]
    (while (and (pos? @pending-work) (< (System/currentTimeMillis) deadline))
      (Thread/sleep 10))))

(use-fixtures :each (fn [f] (reset-state!) (f) (drain-background-work)))
```

A 30 s deadline costs nothing when the condition holds quickly; a 2 s deadline fails on a busy machine.

Every warm check now watches for this (section 7): a test that returns while a `future`/
`send-off`/`send` task it submitted is still running, or while a thread it started is alive,
is listed in `leaks` with what is still running and where, and a failing test that started
while that work was in flight carries `contaminated-by`. A drain fixture runs inside the
window, so a drained test reports clean: the detector shows the fix working. To ratchet the
class once your tests drain, set `:kaocha.plugin.leak-detection/fail-on-leak true` in
`tests.edn` (or pass `--fail-on-leak`). To get the same report from the cold gate, add
`:kaocha.plugin/leak-detection` to `:plugins` in `tests.edn`; it needs only Kaocha.

### After moving functions between namespaces, call through the alias

`(:require [my.render :refer [render-page]])` in a warm JVM keeps the caller bound to the OLD var if the caller's namespace already defined that name. Tests pass warm on stale code and fail cold. Use alias-qualified calls (`render/render-page`) after any move, and point `with-redefs` at the new var. The cold full suite is what catches this; keep it as the commit gate.

The warm loop now detects this case: the check fails at `stage: stale-image` with a `STALE`
entry naming the namespace and symbol (section 7), and `test-focus --repair-stale` repairs it
in the same JVM. Why the alias works: an alias-qualified call resolves through the home
namespace's mapping when the caller compiles, so reloading the caller picks up the new var;
a `:refer`ed bare name resolves through the caller's own mapping, which is the thing that
goes stale.

### Split wall-clock tests out of the commit gate

Tests that assert a time budget pass and fail on identical code depending on load. Tag them and give them their own suite:

```clojure
;; tests.edn
{:tests [{:id :unit :test-paths ["test"] :ns-patterns ["-test$"] :skip-meta [:perf]}
         {:id :perf :test-paths ["test"] :ns-patterns ["-test$"] :focus-meta [:perf]}]
 :fail-fast? true}
```

```make
runtests-once:   # the commit gate; output saved, kaocha's exit code kept
	@bash -o pipefail -c 'bin/kaocha --fail-fast unit 2>&1 | tee TEST-OUTPUT.txt'
perftests:       # run on a quiet machine; every timing reported
	@echo "Load: $$(uptime | sed 's/.*averages: //')"
	@bash -o pipefail -c 'bin/kaocha --no-fail-fast perf 2>&1 | tee TEST-OUTPUT-perf.txt'
```

`:skip-meta` is honored by warm `test-focus` runs as well. A global `:fail-fast? true` stops the perf suite at its first slow test, so pass `--no-fail-fast` there. In the warm loop, `test-focus --perf` runs the `^:perf` tests directly (it un-skips `:perf`, never fails fast and prints the load first; see section 7). For a timing test itself: warm up at the measured size first, take the best of 3 runs, and never read a timing taken above ~1.5 load per core.

### Keep the cold full suite, in the background, with its output saved

The warm loop is the inner loop; a cold `make runtests-once` before each commit is the gate. Run it in the background and tee it to a file: an unsaved failure from a flaky run cannot be diagnosed afterwards.

### Shell quoting

In zsh, `test-focus $NS` with `NS="a-test b-test"` passes ONE argument and the check is refused. Spell namespaces out, or use `${=NS}`.

### Reading timings

Note the load average beside every timing you report. On a laptop with large swap use, an idle JVM is paged out and its next check can take many times longer. That measures the machine, not the code.

## Quick reference

```sh
KS=~/src.local/kaocha-sublime
$KS/bin/warm-jvm     --root R [--aliases :a:b] [--idle-minutes N] [--max-check-minutes N]
$KS/bin/warm-jvm     --list                            # list runners across roots
$KS/bin/warm-jvm     --reap [--yes]                    # preview or perform cleanup
$KS/bin/test-focus   --root R [--aliases :a:b] NS|NS/VAR... # focused check
$KS/bin/test-focus   --root R --repeat 10 NS/VAR            # flake hunt: tally + verdict
$KS/bin/test-focus   --root R --perf [NS...]                # ^:perf tests, load first
$KS/bin/sublime-loop --root R [--aliases :a:b] status     # is it up?
$KS/bin/sublime-loop --root R down                        # stop
$KS/bin/sublime-loop list
$KS/bin/sublime-loop reap [--yes]
```
