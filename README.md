# kaocha-sublime

[Shared redefinition and dynamic-resolution ratchets](docs/RATCHETS.md). They stop accidental growth of with-redefs and dynamic resolves in repositories we own. They are not a security control: deliberate defeat (a crafted git environment, replace refs, an edited baseline) is out of scope by design and is caught in code review ([trust boundary](docs/RATCHETS.md#trust-boundary)).

**Adopting the warm test loop (`warm-jvm`, `test-focus`) in a repo or worktree:
see [docs/SETUP.md](docs/SETUP.md).**

## The babashka-first loop

```text
test-focus some.namespace-test  (.bb-first set to auto)
          |
   verified in babashka?  (the list comes from parity)
      |            |
     yes           no
      |            |
 babashka, cold    warm JVM
      +---- parity compares both runtimes. The JVM decides merges. ----+
```

With `.bb-first` set to `auto`, `warm-jvm --root DIR` defers startup until a
check needs the JVM. Run `warm-jvm --root DIR --force` to start it immediately.
Lazy startup shipped in [#30](https://github.com/realgenekim/kaocha-sublime/pull/30).

1. **Keep the project as it is.** Leave `deps.edn`, Kaocha config, and test
   files as they are. The loop reads the classpath from `clojure -Spath` with
   the selected aliases and runs babashka with an empty config. Keep the
   generated files under `.dev-loop/` out of Git.
2. **The JVM decides merges.** A babashka check says so on its first line and
   marks its receipt `authority: false`.
   [LOOP-BB-AUTHORITY-039](docs/intent/registry.edn#L471) · [runner tests](test/test_bb_check.py)
3. **Off by default.** The JVM serves checks by default. Opt in for this project
   after parity passes for its current environment.
4. **Pin one babashka version.** A missing or wrong version produces an install
   command. In auto mode the check falls back to the JVM.
   [LOOP-BB-PIN-042](docs/intent/registry.edn#L489) · [pin tests](test/test_bb_auto.py#L107)
5. **Let the verified list shrink.** A disagreement in parity or shadow drops
   the namespace. When an automatic babashka check fails to run and the same
   JVM check passes, the selected namespaces are dropped too. Only passing
   parity can grow the list.
   [LOOP-BB-SHRINK-043](docs/intent/registry.edn#L495) · [fallback tests](test/test_bb_auto.py#L222)

### How a repository opts in

Run these from the project root with the loop's `bin/` on your `PATH`.

1. `printf '%s\n' '1.13.224' > .bb-version` writes the exact babashka version
   to use. Pick the version you want to verify. See the
   [install command](docs/SETUP.md#the-babashka-first-loop) if the pin is refused.
2. To see what loads before opting in, run `sublime-loop bb-census --root .`
   by hand. It prints the share of namespaces and tests that load, up to
   three common causes for those that fail, and a JSON receipt.
3. `sublime-loop parity --yes-start-jvm` allows parity to start a warm JVM.
   Parity compares test membership, verdicts, and assertion counts in eligible
   census namespaces. It prints the result, compared and agreed namespace
   counts, elapsed time, and any differences or unverified namespaces.
4. `sublime-loop bb-opt-in shadow` writes `shadow` to `.bb-first` and prints
   `Enabled Babashka shadow in …`. The JVM answers and babashka compares in the
   background. Use `sublime-loop bb-opt-in auto` to write `auto` and print
   `Enabled Babashka auto in …`. Auto uses babashka when every requested
   namespace is verified and eligible. It sends other checks to the JVM.
   Commit `.bb-version` and `.bb-first` if you want to share the setting. Each
   checkout needs its own passing parity record. Without one, `bb-opt-in`
   refuses to write the mode and auto routes checks to the JVM.

In an opted-in checkout without a local census, the first focused check builds
it automatically. Shadow does this in the background after returning the JVM
answer. Auto builds it before routing and still requires passing parity.
If the census fails, the JVM answers and the diagnostic gives the manual census
command. In shadow, look for the diagnostic in `.dev-loop/bb/shadow.log`.

### What does not work

Babashka runs plain `clojure.test`. Use the JVM for Kaocha plugins and hooks.
CPU-heavy tests can be slower in babashka. Use
`test-focus --root . --runtime jvm some.namespace-test` for those.

### Reading the stats

A scratch project ran three auto checks after parity passed and its setup JVM
stopped.

```text
$ sublime-loop stats
Stats for root '/home/example/bb-first-example'
bb: 3 checks, median 0.069 s, p90 0.127 s
jvm: 0 checks, median n/a, p90 n/a
shadow: 0 checks, median n/a, p90 n/a
Served by bb: 100.0%
Could be served by bb: 100.0%
JVM starts avoided: 1
GB-minutes of JVM not held: 15.00 (1 GB, Part A (Anvil, 978 MiB idle PSS after 20 checks))
Shadow: 0 agree, 0 disagree, 0 skipped
Shadow median JVM minus bb time: n/a
Disagreements: 0
Top JVM route reasons: none
A session is the period shown (all recorded checks).
/home/example/bb-first-example: no JVM started this session
```

Median and p90 use the wall time recorded in each check. P90 is the
nearest-rank 90th percentile. `Served by bb` counts checks answered by
babashka. `Could be served by bb` also uses eligibility from shadow or replay.
A shadow comparison with a matching JVM record counts once in those shares.
The shadow breakdown shows comparisons that agreed, disagreed, or were skipped.

The report counts an avoided JVM start when a babashka check begins without
a running JVM and outside an existing avoidance window. It estimates 1 GB
saved for up to 15 minutes or until the next recorded JVM check for that
project. Three nearby checks count as one window in this example. In the
same run, checking a JVM-only namespace then lowered the estimate to
0.09 GB-minutes.

The selected period is the session. The default covers all recorded checks.
A JVM start line shows when the first start was recorded, which namespaces
needed it, and the route reason. Otherwise, when every record shows that
the check started no JVM, the report says `no JVM started this session`.

The loop writes check records to `~/.local/state/kaocha-sublime/stats.jsonl`.
Set `KAOCHA_SUBLIME_STATE_DIR` to use a different directory. The check's receipt
and exit code carry its result. Set `KAOCHA_SUBLIME_SEAT` to identify the calling
seat in new stats records. The loop falls back to `CD_SELF_HANDLE` and uses up
to 64 characters. Reports group records with a seat under `By seat` in text and
`by_seat` in JSON.

Run `sublime-loop stats` from the project root. The first line names the report
scope. If the selected root has no checks in the requested period and other
roots do, the text report suggests `--root DIR` or `--all`. Use
`--all --since 24h` for the last day across projects or `--json` for structured
output. Across projects, the report excludes roots
under the system temporary directory or `/tmp` and shows the exclusion count
as `excluded_temp_roots` in JSON. It keeps `/var/tmp` benchmark checkouts outside
the configured temporary directory. Add `--include-temp-roots` to include
every root, including scratch checkouts inside that directory. A report scoped
to one root includes that root's records as usual. See the
[direction document](docs/direction/2026-11-29-babashka-first-loop.md) for the
experiment behind the loop.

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

The warm runner defaults to `-XX:SoftRefLRUPolicyMSPerMB=0` to limit
[metaspace growth across reloads](docs/observations/2026-11-29-reload-growth-is-clojure-classcache.md)
and speed up checks (16.2% lower median on Anvil), and you can override it with
`JAVA_OPTS` or the selected alias's `:jvm-opts`.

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

Experimental plugins for **Kaocha 1.91.1392**, Clojure 1.12, Java 17+:
atomic run receipts, conservative affected namespace selection, and an agent reporter
with content-bound status. Exact agent image attestation currently requires Linux
inode change-time support; unsupported filesystems remain identity unknown.

Add the local checkout and explicit heap options to your test alias:

```clojure
:extra-deps {local/kaocha-sublime
             {:local/root "/home/forge/src/kaocha-sublime"}}
:jvm-opts ["-Xms64m" "-Xmx512m"]
```

Enable both in `tests.edn`, after your other plugins:

```clojure
#kaocha/v1
{:plugins [:kaocha.plugin/affected :kaocha.plugin/run-receipt]
 :kaocha.plugin.run-receipt/dir "target/kaocha-runs/"
 :kaocha.plugin.run-receipt/include-tests? true}
```

Run your normal Kaocha command with `--watch`, or add
`--affected-since HEAD` (a commit SHA works too). `--affected-since :tracker`
requires watch tracker state; absent state produces a loud full run.
A plain run without watch or this option runs the configured suite normally.

Every run reserves `<id>.edn.tmp` while in progress. Completion writes
`<id>.edn.ready`, atomically renames it to `<id>.edn`, then atomically publishes
`LATEST` (temporary file plus rename) before removing the running reservation.
`LATEST` contains `{:path <absolute-receipt-path> :run-id <id> :finished <UTC>}`.
A killed test has no completed verdict. IDs default to
UTC plus UUID. `KAOCHA_RUN_ID` overrides the ID and must be unique for each run;
reuse or unsafe path characters fail loudly. Files are never overwritten.
Admission refusals, including heap-cap refusal before loading, honor the same
`KAOCHA_RUN_ID` and publish to `<id>.events`; launchers need no directory diff.
The last line of normal run output is `RUN-RECEIPT <absolute path>`.
Watch lifecycle messages can follow this marker.

Receipts contain UTC timestamps, elapsed milliseconds, test/assertion totals,
failure details, a SHA256 config hash, Git HEAD when available, JVM PID,
Kaocha/plugin versions, selection data, `:trigger {:files [...] :at <UTC>}`,
and `:auto-followup?` (boolean). Watch triggers contain canonical paths reported
by Kaocha's actual queue, including batched events. Initial runs and Enter have
empty file lists; only Kaocha's automatic rerun branch sets `:auto-followup? true`.
The trigger stamp records when that batch was accepted for rescan. Expected and actual values are
printed strings so arbitrary test objects remain safe to read with `clojure.edn`.
Optional test details include outcomes and Kaocha's captured output (stdout and
stderr share its capture buffer). Keep retention policy outside the test runner.

`kaocha.api/run` and `kaocha.repl/run` both return
`:kaocha.plugin.run-receipt/path`. The latter needs a narrow, idempotent adapter
around Kaocha's totals reduction: upstream discards extra keys. It preserves
paths only on tagged suite results and refuses untested Kaocha versions.

For direct `kaocha.api/run` in agent mode, require
`kaocha.plugin.run-receipt` before the first call so its whole-run `finally`
adapter is installed. CLI and REPL configuration already load the plugin before
running. A first direct call that lazily loads the plugin from inside `api/run`
refuses before acquiring a lease; subsequent calls use the installed adapter.
Aborted agent runs retain typed `STATUS refused/protocol-error` evidence and
release their leases, including on load errors and interrupts. Under the
directory lock, a new run reclaims dead PID/start reservations, preserves the
`INTERRUPTED` tombstone, and emits `STATUS killed/process-dead` for each reclaimed
run ID in its stream. Readers continue to the new run's own completion record.

A coldstart harness can put this line in its boot block after its initial probe:

```text
TEST-RECEIPT /absolute/worktree/target/kaocha-runs/<actual-run-id>.edn
```

Use the returned `:kaocha.plugin.run-receipt/path` value to fill it. Do not infer
a receipt from a timestamp or choose the newest file from another run.

## Agent view: save, mark, follow

Enable `:kaocha.plugin/run-receipt` after the other plugins, then select
`:reporter [kaocha.report/agent]` in `tests.edn` or pass
`--reporter kaocha.report/agent`. `KAOCHA_AGENT=1` also selects this view when the
receipt plugin is enabled. Every launcher must supply `-Xms64m -Xmx512m`;
agent mode checks JVM input arguments and effective maximum heap before loading
any tests, refusing missing/oversized cap evidence with `STATUS refused/heap-cap`.
The default policy ceiling is 536870912 bytes; configure it with
`:kaocha.plugin.run-receipt/heap-ceiling-bytes`.

From the project worktree, after saving:

```bash
/home/forge/src/kaocha-sublime/bin/kaocha-status --mark test/my_app/core_test.clj
/home/forge/src/kaocha-sublime/bin/kaocha-status --follow --token TOKEN_FROM_MARK --timeout 120
```

MARK prints one `STATUS` JSON record containing an opaque `token`. Its manifest
binds the canonical workspace, runner session, configuration/classpath generation,
content hashes, deleted requested paths, and required scope. Identical candidates
and scopes coalesce. MARK launches no JVM. By default the required scope is the
full configured suite; add `--ns my-app.core-test,another-test` **to MARK** to bind
an explicit namespace scope. Namespace scopes require all tests in each requested
namespace under the declared gate, including tests a focused retry skipped.
Declared `:skip-meta` exclusions count as covered and are recorded with their
matching rules in the receipt; they never add to passing assertion counts.

FOLLOW blocks in one Babashka process and prints exactly one matching `RUN-DONE`
or one `STATUS`. It exits **0** for an exact candidate with required coverage and
pass, **1** for verified red on an exact candidate, **2** for unknown, incomplete,
uncovered, superseded, killed, refused, or timeout. Verified red does not claim
that every required check finished. `--token TOKEN` without `--follow` makes one
current observation. `--dir` defaults to `target/kaocha-runs/`; no heartbeat is
emitted. Timeout ends the wait and never kills or replaces the JVM.

An overwrite gives `superseded`; a requested path outside the runner's watched
roots gives `uncovered`. A run that finished before MARK can match by content.
An old LATEST green cannot satisfy a different candidate. PID **and start identity**
identify a killed active run; status reports death without requiring cleanup.
`bin/kaocha-reap --dir DIR` preserves that interrupted identity while retiring dead
reservations. An unchanged automatic follow-up carries a parent ID and digest;
status selects its matching primary. Runs are serialized per JVM and receipt directory.

Runner events live in `<id>.events`, an owned destination separate from test
stdout/stderr. A clean run emits `RUN-START` and `RUN-DONE`; FAIL records are bounded
to 20 events and 16 KiB per run. DONE reports shown/omitted counts. START precedes
load; DONE follows final receipt rename and LATEST publication. Status reconstructs
that identical DONE from the authenticated receipt, so lost terminal output does
not require another test run. Captured test output is bounded to 16 KiB per test
and 64 KiB in the receipt's diagnostic artifact. Capture bypass, JVM diagnostics,
and launcher output remain the launcher's separate diagnostic stream.

Cold `kaocha.runner` uses `mode=gate`; warm `kaocha.repl/run` uses `mode=probe`;
watch uses `mode=watch`. A fresh uninstrumented warm image is **identity unknown**.

Warm adapters should use the supported reload-and-run entrance:

```clojure
(require '[kaocha-sublime.probe :as probe])
(probe/run '[my-app.core my-app.core-test] {:suite :unit})
```

Relay only the returned `:events` file and use `:exit` for the run's outcome.
`:path` is the completed receipt, or nil on an aborted load; the returned `:error`
belongs in diagnostics. Reservation and START precede reload, so mistyped
namespaces produce typed load evidence and leave the next probe usable.
This entrance unloads namespaces using the watcher's tools.namespace machinery
before requiring them; deleted Vars therefore disappear. Supply source
namespaces before their test/dependent namespaces. It does not discover or
reload unnamed dependents, repair retained object/Var references elsewhere, or
attest a whole warm image. Reload-disabled namespaces refuse. Probe identity
remains unknown; token acceptance still requires the independent image proof.
Plain `require :reload` and the legacy adapter retain Clojure's stale-Var behavior;
`sublime-loop check` does not: after each closure namespace reloads, it unmaps the vars
its file no longer defines (`kaocha-sublime.reload`, never `remove-ns`, so `defonce` state
survives) and lists them in the receipt's `unmapped`.

Hash equality alone never attests its already-loaded Vars. Watch binds candidate
hashes to the actual namespace reload and observed generation. Inode change times
also reject transient save-and-restore during load/run. Config/classpath changes
invalidate the warm image; restart through the bounded launcher. External REPL
adapters must call `kaocha-sublime.image/invalidate!` after untracked evaluation
that may change project Vars. This is a cooperative runner contract, not isolation
from arbitrary code in the same JVM.

`--since FILE|STAMP` remains a compatibility freshness hint and returns identity
unknown (exit 2). The old mtime-only text is available explicitly with `--legacy`
for human tooling; its exit status is not an agent acceptance contract. The
[grammar and migration contract](docs/agent-v1.md) specifies every field and the
PROBE/GATE adapter boundary. Never infer a verdict from raw stdout.

Kaocha's watcher still determines which filesystem events schedule a run. It can
miss rename-style saves and ignores delete notifications. MARK/FOLLOW will not
manufacture a run: use a watched in-place save, Enter, or an explicit bounded run.
Hash-detected changes are fed into the existing reload tracker, including
same-mtime changes and removal of isolated namespaces.

## Affected selection and validation

Selection uses Kaocha's own tools.namespace graph, includes changed test
namespaces, and excludes unrelated namespace groups before execution. An initial
watch run is full. Unknown inputs, resources/configuration changes, missing graph
coverage, deleted files, scan errors and unsupported test types fall back loudly.
A content snapshot covers the configured source/test roots, resources, `deps.edn`
and `tests.edn`; add other file roots with `:kaocha.plugin.affected/paths`.
The specimen configurations do not watch root-level `deps.edn`/`tests.edn`
edits themselves: these enter the snapshot at the next watched event. Use the
explicit SHA option for such changes, or configure upstream watch coverage.
Kaocha reloads before test selection, so source reload cost remains. The immediate
unchanged watch follow-up after focused green reuses the selection once; Enter
subsequently requests a full run. Existing explicit test filters still apply.

The receipt limitation is its upstream integration boundary: the REPL adapter
is version-pinned and the end marker cannot control subsequent watcher, plugin,
or background-thread output. The selection limitation is static dependency
coverage: runtime-only coupling and an edit that the upstream watcher never
signals cannot be inferred. Use declared namespace dependencies and editor saves
that generate watch events; disable narrowing when static coverage is inadequate.
Use one JVM per worktree; concurrent Kaocha runs in one JVM are unsupported.

Validation: `clojure -J-Xms64m -J-Xmx512m -M:test`, `python3 scripts/process_witnesses.py`,
`python3 scripts/cli_witnesses.py`, and `~/bin/clj-kondo --lint src test`.
Verify the retained run artifacts without recreating worktrees with
`clojure -J-Xms64m -J-Xmx512m -M scripts/verify_evidence.clj`.
The process witnesses use `/var/tmp/forge/kaocha-sublime-fx/` and kill exact PIDs.
The stopwatch harness is adapted from the supplied baseline; raw evidence and
its limitations live in `evidence/` and `docs/plan.md`.
The normal suite includes the bidirectional
[linked-intent contract](docs/intent/registry.edn) and status state-space tests;
Babashka is required. `scripts/status_watch_witness.py` runs the real-watcher
acceptance sequence in a fresh mvr fixture under `/var/tmp/forge/kaocha-status-fx/`.

Release work: choose a license and published Maven/Git coordinates after the
remote exists; upstream the summary-path adapter; test a supported Kaocha version
matrix and other plugin ordering/reporters; set a release version and CI gates.
No Maven artifact has been published.

Agent process witnesses: `python3 scripts/agent_witnesses.py` and
`python3 scripts/agent_watch_witness.py`. The MVR ceiling witness is
`python3 scripts/agent_mvr_witness.py` (an isolated, fresh fixture is required).
Each witness JVM uses `-Xms64m -Xmx512m`; raw results are retained under
`evidence/agent-v1/`. These are correctness and absolute wall/byte measurements,
not a matched speedup claim.

## Warm runner (sublime-loop)

`bin/sublime-loop` keeps one owned, test-only nREPL JVM per project root and
checks named namespaces in it. Repos call it from here, through a
`~/bin/sublime-loop` launcher or a `$(SUBLIME_LOOP)` make variable:

```sh
sublime-loop --root <dir> up            # boot (or attest) the runner
sublime-loop --root <dir> check NS...   # reload the dependency closure, run NS
sublime-loop --root <dir> check NS/VAR  # same, but run only that test var
sublime-loop --root <dir> --repeat 5 check NS   # same selection 5x; per-test tally, verdict
sublime-loop --root <dir> --perf check [NS...]  # only ^:perf test vars, each timed
sublime-loop --root <dir> status
sublime-loop --root <dir> down
```

`--root` (default: the current directory) is the directory with `deps.edn`. All
state lives in `<root>/.dev-loop/`. `--aliases` (default `:test`, plus `:sublime`
when the repo defines it) names the project's deps aliases; the script always appends
its own `-Sdeps` alias `:kaocha-sublime/library` (this checkout by absolute path,
nrepl, tools.namespace, `-m kaocha-sublime.runner`), so no repo alias names the library; `--env KEY=VALUE` adds runner environment, where
`{state_dir}` expands to `<root>/.dev-loop`. Every command prints one
`dev-loop.v1` JSON receipt and writes it to `result-<uuid>.json` and
`last-result.json`. Exit 0 = ready/stopped/pass, 1 = fail/stale/tainted/failed (failed: the warm JVM did not start; `error_detail` says why), 2 = unknown.
A failed `check` receipt carries `failures` (each failing assertion: test var, `file:line`,
message, `testing` context, expression, bounded `expected`/`actual`, and the test's captured
stdout/stderr tail) and `failures-omitted`, and prints a readable block of the same on
stderr after the JSON line. Every `check` receipt also carries the 1-minute load at its
start and end (`load_1m`, `cpus`, `per_core`, `load_1m_end`) and `slowest`, the N
(`--slowest N`, default 5) slowest test vars with durations in ms; the stderr block starts
with one line naming both. `--repeat N` (1-50) reruns the selection N times in the warm JVM
(reloading the dependency closure only when files change) and adds `repeat`: a per-test
tally and a verdict, `stable-pass`, `stable-fail` or `flaky`. `--perf` runs only `^:perf`
test vars (of the named namespaces, else of every test namespace), never fail-fast, prints
the load first and lists each duration in `perf-tests`. A definition deleted from a file is
unmapped from the warm JVM at the next check and listed in `unmapped`; a reload that leaves
mappings unlike the files (a `:refer` that did not take after a move, a namespace still
mapping a deleted var) fails at `stage: stale-image` with `kind: stale` failures and a
`stale` map, never `pass`, and keeps the JVM warm; `--repair-stale` unmaps, reloads and
re-checks inside the closure. Every check also reports `leaks` (tests that returned while
background work they started was still running, with what and where) and marks a failing
test that started during it with `contaminated-by`; `--fail-on-leak` makes each leak a
failure. Projects can enable `:kaocha.plugin/leak-detection` in `tests.edn` for the cold
gate too. Field reference:
docs/SETUP.md section 7.

A repo needs no alias for the library. An optional `:sublime` alias carries only
project extras (for example `:extra-paths ["dev"]`); see docs/SETUP.md. `bin/warm-jvm`
(= `up`) and `bin/test-focus` (= `check`, with a loud `COLD START` restart) wrap the
CLI. `warm-jvm` requires `--root DIR`; bare `test-focus` uses the current directory
only when it has a recorded warm JVM. `--help` or `-h` prints usage
without contacting a JVM. For example, `bin/warm-jvm --root .` and
`bin/test-focus --root . my.app.core-test`. Optional Makefile lines:

```make
sublime-up: ; $(SUBLIME_LOOP) --root . up
sublime-status: ; $(SUBLIME_LOOP) --root . status
sublime-check: ; $(SUBLIME_LOOP) --root . check $(NS)
sublime-down: ; $(SUBLIME_LOOP) --root . down
```

A dead runner no longer wedges the loop. Before contacting nREPL, the CLI proves
the recorded pid is a live java whose command line carries the record's generation
and that it owns the recorded port (`lsof`). Otherwise the record is archived to
`session.stale-<pid>-<UTC>.json` (never deleted or overwritten): `up` boots fresh,
`status`/`down` report `stopped` with `stale_record`, and `check` asks for `up`.
A process whose ownership is not proven is never signalled. A live, owned runner
that does not answer nREPL is `unverified` (exit 2): the identity probe waits and retries
in proportion to the 1-minute load per core (bounded), counts a late answer, and otherwise
reports the evidence (pid, port, generation, attempts, load). It keeps its record, is never
reported ready, and no second JVM is started for the root; `down` can still stop it.

The restart fingerprint reads `deps.edn` and `tests.edn` as EDN: comments, whitespace, key
order and aliases the runner does not use do not restart the JVM; `:deps`, `:paths`, other
top-level keys and the used aliases do. A reload error (for example a syntax error) is a
`fail` at `stage: reload` naming the namespace, `file:line` and message; the JVM stays warm,
and the next check reloads the closure again, which repairs the namespace.

Never vendor `bin/dev-loop` or `dev/feedback.clj` into a repo. Improvements land
here, with tests: `python3 -m unittest discover -s test -p 'test_*.py' -v`.

For a one-off Babashka check with your own classpath, run
`bin/bb-test -cp src:test my.app-test my.other-test/example`. It exits 0 on pass,
1 on failure and 2 on missing evidence (even if a test calls `System/exit 0`).
It skips the census and project bb.edn. Results are advisory. Use `test-focus`
for the normal JVM or parity-checked auto route.

### Independent namespace batches

Run `bin/test-batch --root . --workers 2 a-test b-test c-test` for advisory
feedback. Each free JVM takes the next namespace, longest known first. Defaults
are two JVMs per batch and four across batches using the same user state directory
and `--shared-workers` limit. A full pool returns 2. Like `test-focus`, the command
accepts `--aliases`. Workers use normal JIT settings, private temporary folders
and separate logs and receipts under `.dev-loop/batches/`.
The project directory, ports and external services are still shared. Use only
independent namespaces. Suite hooks run per namespace. Exit 1 means failure and
2 means incomplete evidence or worker trouble. Keep using the warm JVM for edits.
