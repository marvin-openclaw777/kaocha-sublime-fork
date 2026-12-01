# The babashka-first loop (design)

Cites: new LOOP-BB-CENSUS-040 (P1). Later pieces add LOOP-BB-PIN (rule 4, lands with P2), LOOP-BB-AUTHORITY
(rule 2, P2) and LOOP-BB-SHRINK (rule 5, P2/P4); numbers are assigned when they land.
P2b cites LOOP-BB-PIN-042 and LOOP-BB-SHRINK-043.
Order: `~/.local/state/watch-seat/orders/kao0-bb-first-loop.md`. Gene, verbatim: "go!  holy cow!!!"
Pre-review (Fable, 2026-11-30): CHANGES, 12 findings, all folded in below; experiments on bb 1.12.209.

## Problem

A warm JVM holds about 1 GB, and the laptop's real limit is how many JVMs it holds at once. On marvin-voice-remote,
304 of 686 tests load and run unchanged in babashka (407 with bb 1.13.224). Across 12,097 assertions there were
0 verdict or count disagreements, and a cold focused check takes 0.17 s against 1.59 s warm. The loop should send
those namespaces to babashka and start a JVM only for the rest. The JVM stays the only authority.

## Decisions shared by every piece

1. **No rewriting in the project.** Babashka gets the project's own classpath, computed by the project's own
   tools.deps: `clojure -Spath -M<aliases>`, with the same aliases the warm runner uses (`default_aliases` or
   `--aliases`). The kaocha-sublime library alias is not added, and nothing is curated by hand.
2. **How bb runs:** always `bb --config <cache>/empty-bb.edn --classpath <classpath text> ...` with cwd R.
   - `empty-bb.edn` holds `{}`, so a project's own `bb.edn` cannot add paths or deps.
   - Never `:paths` in a generated bb.edn: an absolute entry throws "is not a relative path", and relative ones
     resolve against the bb.edn's own directory.
   - A JVM-only jar on the classpath is just a load failure.
   - **bb built-ins win** over classpath copies (clojure.string, cheshire, tools.logging were ignored), so bb's
     bundled version silently replaces the project's pinned one; only parity (P4) sees that. A classpath copy loads
     only when bb lacks the namespace (data.json on 1.13.219, which fails on `definterface`). bb also prefers
     `.bb` files over `.clj`.
3. **Cache:** `<root>/.dev-loop/bb/`; SETUP already tells every repo to gitignore `.dev-loop/`.
   - `classpath`: the exact text;
   - `empty-bb.edn`;
   - `census.json`;
   - `dropped.jsonl` (append-only, P2/P4; appending needs no runner lock). The verified list is per user (decision 6).
4. **Two keys.**
   - `env_key`: sha256 over deps.edn bytes, the alias string, the bb version number, the classpath with in-root entries relative to R, and
     `BB_SCHEMA` (a constant bumped whenever the census or parity logic changes). Absolute entries reached
     through a symlink to R are relative to R as well.
     It gates **verified** and the **opt-in**.
   - `census_key`: `env_key` plus the sorted (path, sha256) of every `.clj`/`.cljc`/`.bb`/`.edn` file under every
     **directory** entry of the classpath, including `:local/root` directories outside R; jar entries are covered
     by the classpath text in `env_key` and by sorted (path, size, mtime in nanoseconds) tuples in `census_key`.
     Rebuilding a jar at the same path invalidates the census when its size or mtime changes. Stat calls keep
     jar fingerprinting compatible with P2b’s under-100 ms routing budget. The key gates the census cache.
   So editing a test file reruns the census, but verified stays valid, and `auto` keeps serving bb through an
   edit-check loop.
5. **Pin (rule 4):** a committed one-line file `<root>/.bb-version` holding an exact version (`1.13.224`).
   - **Resolving bb:** first `~/.local/share/kaocha-sublime/bb/<pin>/bb`; then PATH `bb`, but only if its parsed
     version (from `babashka v1.13.224`) equals the pin. With no pin, PATH `bb`.
   - **Refusal:** the install line is
     `bash <(curl -fsSL https://raw.githubusercontent.com/babashka/babashka/master/install) --version <pin> --dir ~/.local/share/kaocha-sublime/bb/<pin>`.
     The builder verifies that install line on Linux.
   - P1 only records `bb_version` and `bb_pinned` and allows a version mismatch. Refusal lands in P2 (LOOP-BB-PIN).
6. **Lists (rule 5)** — candidates, verified and dropped:
   - **candidates** = the namespaces that loaded in the census.
   - **verified** = written only by a passing parity run for the canonical project root and current `env_key`.
     It lives at `~/.local/state/kaocha-sublime/bb/verified/<project>/<env_key>.json`, where `project` is the
     first 16 hex digits of the SHA-256 of the root’s real path. Schema:
     `{"root": "/canonical/project", "env_key": "...", "bb_version": "...", "namespaces": ["a.b-test", ...], "at": "..."}`.
   - **dropped** = one JSON line per event: `{"ns", "reason", "at", "env_key"}`.
   - `auto` serves verified minus dropped. `--runtime bb` serves any candidate with the banner.
     Parity excludes drops for the current environment.
   - **opt-in:** `sublime-loop bb-opt-in` writes `shadow` or `auto` to `<root>/.bb-first` without staging or committing it.
     It requires a verified list for the canonical project root and current `env_key`.
7. **Authority banner (rule 2):** any result served by bb says so on its first line, and its receipt carries
   `"runtime": "bb"` and `"authority": false`. Merge gates read only JVM receipts.
8. **Code location:** bb code lives in a new `bin/sublime_bb.py`, so landing it does not change the warm runner's
   fingerprint. `bin/sublime-loop` gains only a dispatch before the lock, like `list` and `reap`. If the
   fingerprint does hash the new module, exclude it there and say so.

## P1: `sublime-loop bb-census --root R [--aliases A] [--refresh] [--classpath-file F]`

- **Namespaces:** every `.clj`/`.cljc`/`.bb` file under the classpath's directory entries inside R. The ns
  symbol comes from the first top-level `ns` form. One invocation of the resolved bb runs in R with the
  same empty config as the load probes. It reads all candidate paths in a single batch with bb’s reader,
  read-eval disabled and reader conditionals enabled for `:bb` and `:clj`. It returns one JSON document.
  Files with reader errors or no namespace get rows with `ns: null` and cause `unreadable` or `no-ns`,
  respectively. Only rows with a namespace go through the load probe.
- **Load probe:** one fresh bb per namespace, run in a bounded pool (half the CPUs, at least 1), with cwd R and
  stdin `/dev/null`. Its own stdout is captured, never mixed into the receipt. Each probe gets its own process
  group, killed after 30 s (cause `timeout`). It evaluates
  `(require '<ns>) (prn {:tests (count (filter (comp :test meta) (vals (ns-interns '<ns>))))})`
  with a unique marker, so the test count is bb's own count. Requiring a namespace executes top-level forms.
  The probe never calls test vars. For a namespace that
  fails to load, the test count is a static `(deftest`/`(defspec` regex estimate, labelled `tests_estimated`.
- **First cause:** the first matching rule wins, and `detail` is the matched line plus `Location`.
  1. `jvm-only-library`: the failure's `Location` file is not under R (a jar or an outside dir); the library is
     named from that path.
  2. `class-defining-form`: `Unable to resolve symbol: definterface`, `defrecord/deftype currently only support
     protocol implementations`, `No matching clause: [...]` from `proxy`.
  3. `java-class`: unable to resolve a classname or an import.
  4. `missing-namespace`: `Could not locate <ns>.bb, ...` (e.g. next.jdbc absent from the classpath).
  5. `unresolved-symbol`: any other `Unable to resolve symbol` (a macro or var bb lacks).
  6. `timeout`.
  7. `other`.
  `(:gen-class)` loads under bb and is not a cause.
- **Output:**
  - `census.json`: `census_key`, `env_key`, bb version, pinned, and one entry per namespace or file with a discovery
    error (ns, file, kind, loads, tests, tests_estimated, cause, detail).
  - One JSON receipt on stdout (additive, `"status": "ok"`): the counts, `cached: true|false`, the cache path.
  - On stderr: `bb census (bb 1.13.224, pinned): 36/68 namespaces load (52.9%), 304/686 tests (44.3%)`, then the
    top three causes with counts.
  - On Anvil with a warm tools.deps cache, a matching `census_key` prints the cached Marvin census in under 1 s.
- **Refusals (typed, exit 2):** no bb found, `clojure -Spath` failing (stderr tail included), no deps.edn, or
  a batch reader process failure.
- `--classpath-file F` is the seam: it uses F's text instead of `clojure -Spath`, so the native test needs only bb.
- **Not in P1:** the pin refusal, routing, verified, dropped, opt-in, stats.

## Tests (first; linked from LOOP-BB-CENSUS-040)

- **Python compatibility:** scan `bin/` sources for known APIs and syntax that require Python 3.11.
- **Unit tests:**
  - classifier rules 1–7, on error texts captured from real bb 1.13.224 (keep the captured strings in the test,
    and mark which version each came from);
  - both keys change with each of their inputs and not otherwise; a source edit changes `census_key` and not
    `env_key`;
  - bb resolution order and version parsing;
  - the receipt and summary shape;
  - the cache hit.
- **Native (bb only; skipped when no bb):** discovery fixtures cover nested metadata, reader conditionals,
  discarded declarations, comment forms, unreadable source and files without an `ns` form. A separate fixture
  under a temp dir with `--classpath-file` exercises loading:
  - one namespace that loads, with 2 deftests plus one inside `(comment ...)`: expect tests=2;
  - one importing `java.awt.image.BufferedImage`;
  - one requiring `next.jdbc`;
  - one with `definterface`;
  - one requiring a namespace from a fixture **jar** (built with `zipfile`) whose source uses `definterface`:
    expect `jvm-only-library`;
  - one that prints at load: the receipt stays clean.
  A second run reports `cached: true`.
- **Native `-Spath` path:** gated on `KAOCHA_SUBLIME_NATIVE_CLOJURE=1` and run on Anvil only. It never starts a
  JVM on the laptop.

## Risks

- bb built-ins silently replace a project's pinned library version; parity is the only guard (P4).
- `clojure -Spath` runs a short JVM only when `.cpcache` is stale. Measure the census wall time on Anvil for
  marvin-voice-remote, and put it in the PR.

## P2: the router (split into P2a and P2b per the pre-review; Fable: CHANGES, 14 findings, all folded in)

Shared by P2a and P2b:
- **One process:** `sublime-loop bb-check --root R [--aliases A] --runtime auto|bb NAMES...` both routes and runs.
  - Exit 0 or 1 is the bb verdict, with the receipt on stdout.
  - Exit **75** means "use the JVM": stdout is empty and the reason is on stderr.
  - Exit 2 is reserved for an explicit `--runtime bb` refusal.
  - In `auto`, any exception inside routing means exit 75 with the reason, never 2.
  - The version of a resolved binary is cached by realpath, mtime and size, including for a binary in the pin directory.
  - Target for the whole decision: under 100 ms with the cache warm; report it in the PR.
- **test-focus** calls `bb-check` immediately after argument parsing, **before** the `status` call, and only when
  the runtime is not `jvm`. Exit 75 continues into today's flow unchanged. No `status` and no `up` run on a bb
  route, so no JVM is started.
  - With no `.bb-first` and no `--runtime`, test-focus never calls `bb-check`: zero cost, byte-identical behaviour.
- **First stderr line** whenever `bb-check` ran:
  - `test-focus: babashka 0.17 s (not authoritative: the JVM decides merges)`, or
  - `test-focus: JVM: <reason>`, including `JVM: babashka failed (<reason>)`.
  (LOOP-BB-AUTHORITY.)
- **The runner** (`bb/kaocha_sublime_bb/runner.clj`, outside `src/`), launched as
  `bb --config <cache>/empty-bb.edn --classpath <lib>/bb:<classpath> -m kaocha-sublime-bb.runner --result-file F NAMES...`
  from R, with test stdout redirected to stderr.
  - It writes its result **only to F**. A missing F means a crash, which also covers `System/exit` inside a test
    and tests that print a marker.
  - It catches load errors and reports `stage: load` with the error.
  - It groups vars by namespace, with one `test-vars` call per namespace, so `:once` fixtures run once.
  - An unresolved var gives `status: fail, stage: focus, error: "no such test var: X"`. Zero tests run is never a
    pass.
  - A test var with no assertions fails with Kaocha's message (runner.clj:291).
- **Receipt keys** match the JVM check receipt:
  - `schema`, `root`, `status` (pass|fail|unknown), `stage` when not pass;
  - `counts {tests, assertions, pass, fail, error, pending: 0}`;
  - `failures[]`, each with `kind` (fail|error), `test` (ns/var), `at`, `file` (from the var's meta, relative to R),
    `line`, `message`, `context`, `expr`, `expected`, `actual`;
  - `failures-omitted`, `checks`, `wall_s`, `verification_complete: false`, `proof_pending`;
  - plus `runtime: "bb"`, `authority: false`, `bb_version`, `env_key`.
  - `render_failures` prints the block unchanged.
  - The receipt goes to `.dev-loop/bb/last-result.json`, **never** `.dev-loop/last-result.json`.
- **JVM-only flags:** `--perf`, `--repeat`, `--repair-stale`, `--fail-on-leak` and `--env` route to the JVM, with
  the flag as the reason.

### P2a: the runner, the receipt, and explicit `--runtime bb` (LOOP-BB-AUTHORITY)

- `--runtime bb` serves any candidate namespace, refuses a non-candidate (exit 2, with the census cause), and
  never falls back or drops. A load error, crash or timeout is `status: unknown`, exit 2.
- **Tests:**
  - receipt shape against the JVM receipt keys;
  - the banner is the first stderr line;
  - an unresolved var fails;
  - a zero-assertion test fails;
  - `:once` runs once over two vars of one namespace;
  - a crash (no result file) gives unknown;
  - load-error reporting;
  - `last-result.json` is untouched;
  - with no `.bb-first`, test-focus never calls `bb-check`.
  - Native (bb only): a passing and a failing namespace through the real runner, checking counts,
    expected/actual and file:line.

### P2b: `auto`, the pin refusal, and fallback (LOOP-BB-PIN, LOOP-BB-SHRINK)

- **`auto`** serves verified minus dropped for the current `env_key`, all or nothing: one JVM target sends the
  whole check to the JVM, and the reason names the first target and its census cause. Verification is bound to
  each worktree’s canonical root as described in decision 6.
  - **Change to decision 4:** `env_key` hashes the classpath with entries inside R made relative to R, so worktrees
    share the key.
- **Pin:**
  - No `.bb-version`, or a bb that does not match it: `auto` gives exit 75 with the reason and the install line.
  - `--runtime bb` gives exit 2 with the install line.
- **Fallback:** when a Babashka attempt falls back, `test-focus` runs the JVM check in the same call and exits
  with its code. A passing same-call JVM check drops the whole selection under the fallback-drop contract below.
  - test-focus passes the decision on with `sublime-loop bb-note-jvm --root R --receipt <jvm receipt>` after the
    JVM check.
- **Tests:**
  - every route branch, with verified, dropped and the pin written by the test;
  - fallback with a passing JVM check drops every namespace in the selection;
  - fallback without a passing JVM check drops nothing;
  - exit 75 on a routing exception;
  - worktree key sharing.

## P3: lazy JVM (LOOP-BB-LAZY-047)

In a project with `.bb-first` set to `auto`, `warm-jvm --root R` prints that it has deferred startup.
`warm-jvm --root R --force` starts or confirms the runner immediately. A check served by Babashka returns
before the JVM lifecycle commands. The first JVM-routed check uses the existing `COLD START` path with the
usual idle timer and check limit, and can recycle at its Metaspace threshold
after a JVM check reply (LOOP-RECYCLE-METASPACE-048).

The runner samples used Metaspace inside the check and adds a recycle signal to the reply
when the threshold is reached. For repeats the launcher uses the final run's sample and
waits for all runs before requesting retirement. A check below the threshold requires no
retirement request (LOOP-RECYCLE-REPLY-049). The launcher allows 10 seconds for the
retirement request. If the client times out, the launcher reports it once on stderr
and returns the completed check receipt. For each attempted retirement request, the
receipt includes `recycle_retire_s`, the elapsed seconds spent on that request
(LOOP-RECYCLE-METASPACE-048).

A stats session is the period of recorded checks selected by `--since`, or the entire available log by
default. Per root, the summary shows the first recorded start with its time, selected namespaces and route
reason, or says that no check started a JVM when every row has `jvm_started: false`. A Babashka check with
a session record leaves `jvm_running` unknown because the check does not probe the warm runner. A standalone
manual boot can precede the first stats row.

## Sequence (updated 2026-11-30 for the shadow-and-replay order)

P1 census → P2a runner → P2b auto → **P5 stats** (moved up: shadow writes to its log) → **S1 shadow** → **S2 replay** → P3 lazy JVM
→ P4 parity and opt-in → P6 pilot → P7 docs. The mayor's addition: `~/bbfirst/ORDER-shadow-replay.md`.
Gene, verbatim: "how do we get some real testing done with it?  Or simulated testing?"

## S1: shadow (LOOP-BB-SHADOW-044)

- `--runtime shadow`, or `.bb-first` holding `shadow`. The JVM check runs exactly as today, and the caller gets its
  output, exit code and timing.
- **After** test-focus has printed the JVM receipt, it spawns a detached `sublime-loop bb-shadow --root R
  --jvm-receipt <path> NAMES...`:
  - in its own session or process group, with `nice 10` and a hard time limit;
  - stdout and stderr go to `.dev-loop/bb/shadow.log`, never the terminal;
  - test-focus does not wait for it, and its exit code never reaches the caller.
- **First focused check (LOOP-BB-FIRST-CENSUS-050):** shadow bootstraps a missing
  census in the detached worker before comparison. Auto bootstraps it before
  routing and still requires parity verification. The census lock serializes
  first checks for the root. A failed attempt leaves the JVM fallback and emits
  one stderr line with the manual command (in the worker log for shadow).
  Existing stale census routing still applies.
- **List:** shadow compares candidates minus dropped. Shadow is a comparison and is never authoritative, so it does
  not need verified. A skip records why (the namespace did not load, a flag, no pin, a pin mismatch).
- **Compare** the whole selection: verdict (pass/fail/error) and assertion count (pass + fail + error), with test
  membership where both report it.
  - It appends one stats line with `runtime: shadow`: both verdicts, both counts, both durations, and
    `agree: true|false`.
  - A disagreement appends one drop per selected namespace for the current environment. The shadow record links
    to the immutable JVM wrapper receipt. Stats count the pair as one check in the share and count matching
    comparisons as eligible. Skips leave eligibility unchanged.
  - Complete membership can come from the JVM timing list when it names every test. Different test totals also
    establish different membership when the full names are unavailable. Assertion comparison uses the sum of pass,
    fail and error. Agreement requires evidence of executed tests and valid assertion counts on both sides.
    A Babashka runner crash or timeout records a skip and drops the selected namespaces with the specific
    reason `shadow-crash` or `shadow-timeout`. These skips are excluded from the disagreement count.
  - The detached process group includes the Babashka runner and its ordinary descendants. The supervisor
    gives the runner a shorter deadline so a timeout can be recorded before the 120-second group limit.
- **Tests:**
  - golden: stdout, stderr and exit code with shadow on equal those with shadow off, using a mocked JVM;
  - a bb that sleeps or crashes does not delay test-focus's return beyond a fixed bound (e.g. 200 ms);
  - a disagreement is logged and the namespace is dropped.

## S2: replay (LOOP-BB-REPLAY-045)

`sublime-loop replay --root R --from FILE` reads a TSV headed
`timestamp<TAB>cwd<TAB>namespaces`. The timestamp and working directory can be empty. Each line names a
space-separated selection of namespaces or test vars. Replay runs against R. Historical directories match by
the basename of R or its Git top level. Existing symlink aliases to either directory also match.
`--all-lines` includes other repositories and unattributed rows.
`--limit N` takes the first N matching rows in file order.

Replay checks the source-keyed census for the selected aliases, rebuilding it when inputs change. It reports
lines naming namespaces absent from the census as
stale. When the census is unavailable it reports the stale count as unknown. It uses the router's candidate
list and honors an existing Babashka version pin. A stale or JVM-only selection gets a normal warm JVM check and a
route reason. A candidate selection also runs in Babashka. Replay compares verdict and assertion count, plus
test membership when both receipts expose it. Eligibility in a completed replay requires valid test and assertion
counts from both runs. Incomplete comparisons have their own tally. Replay leaves project source, configuration, and dropped
namespaces untouched.

`--dry-run` reports candidate routing counts. It can populate the census cache without running test checks or
starting a warm JVM. Actual replay requires a
ready warm JVM or `--yes-start-jvm`. Each completed check appends one stats row with `replay: true` and the
invocation ID. Replay prints the normal stats report for that invocation, including the median for each
runtime across the paired checks.

## P5: stats (spec)

- **Log:** `~/.local/state/kaocha-sublime/stats.jsonl`, one per user, append-only, one JSON line per check, written
  with one `os.write` of the complete line on an `O_APPEND` fd (atomic for lines under PIPE_BUF; keep lines under
  4 KB) and no lock. That makes it safe across repos, worktrees and the bb path, and test-focus never waits on it.
  - **Fields:** `at` (ISO UTC), `root`, `repo` (basename of the git toplevel), `runtime` (bb|jvm|shadow),
    `route_reason`, `targets`, `status`, `counts`, `wall_s`, `jvm_running` (a warm JVM for this root was up before
    the check), `jvm_started` (this check booted one), `bb_version`, `env_key`, and for shadow `{jvm, bb, agree}`.
  - **Writers:** `sublime-loop check` (the JVM path, including `jvm_started` when `up` booted it in the same
    test-focus call), `bb-check`, and later `bb-shadow` and `replay` (tagged `replay: true`).
  - A logging failure never changes a check's output or exit code. The failure is counted in the next successful
    line as `log_errors`.
- **`sublime-loop stats [--root R | --all] [--since 24h] [--json]`** prints:
  - checks by runtime, with the median and p90 wall time for each;
  - the share served by bb, and the share bb **could** have served (shadow, and replay-eligible);
  - JVM starts avoided: bb-served checks in sessions where no JVM was running, counted once per idle window
    (15 min);
  - **gigabyte-minutes of JVM not held:** for each avoided start, 1 GB × the minutes until the next JVM check for
    that root, or until the idle timer would have stopped it (15 min), whichever comes first. The 1 GB figure is a
    named constant with its source (the Part A measurement), printed in the output;
  - disagreements (shadow), with the namespaces;
  - the top 5 route reasons for JVM-routed checks (which cause to fix first);
  - "no JVM started this session" per root when true.
- **Tests:** a fixture log, then exact numbers for every line above; append from two processes at once gives
  whole lines; a logging failure leaves the check's exit code alone.

### Stats isolation, temporary roots, and seat attribution

- Test subprocesses that record focused checks inherit a temporary
  `KAOCHA_SUBLIME_STATE_DIR`. Tests that inspect their own log can override it.
  The cold Clojure gate uses receipt tools that do not append check stats.
  (LOOP-BB-STATS-ISOLATION-052)
- Across projects, classify the stored root after resolving aliases. Omit
  records under the system temp directory or `/tmp` from the default `--all`
  totals and disclose the count. Keep `/var/tmp` benchmark checkouts in scope.
  `--include-temp-roots` restores the aggregate over all roots, and a
  root-scoped report still includes the specified root. The log stays append-only.
  (LOOP-BB-STATS-TEMP-053)
- Writers set the optional seat at the common append point from the first
  nonempty value of `KAOCHA_SUBLIME_SEAT` and `CD_SELF_HANDLE`, limited to 64
  characters. The report's `by_seat` counts stats lines for each known seat,
  including shadow comparisons, using the same scope as runtime counts.
  (LOOP-BB-STATS-SEAT-054)

## P1 source traversal contract (written after the third Codex rejection of #19, 2026-11-30)

The stop rule fired on #19. The design held in every round; each rejection was a new edge case in how source
files are found (discarded and comment forms, nested metadata, reader conditionals, symlinked directories,
unreadable directories). This contract ends that class.

- **One function** `source_files(classpath) -> (files, errors)` feeds both namespace discovery and `census_key`,
  so the two can never disagree about which files exist.
- **Roots:** every directory entry of the classpath, inside or outside R.
- **Walk:** `os.walk(root, followlinks=True, onerror=errors.append)`.
  - Each directory is visited once, identified by `(st_dev, st_ino)` from `os.stat`, which follows links. A link
    to a directory already visited, which includes a cycle, is skipped and counted as `links_skipped`.
  - A symlinked file is read through the link, and its key entry is the path as found plus the content hash.
- **Errors:** any traversal error, an unreadable file, or a stat failure makes the whole census `status:
  "unknown"` with `cause: "source-unreadable"` and the first failing paths. It is **never** `ok` with reduced
  totals, and it is never cached.
- **Suffixes:** `.clj`, `.cljc`, `.bb` for namespaces; the same plus `.edn` for the key.
- **Tests:**
  - a symlinked directory inside `src` is discovered, and editing a file under it invalidates the cache;
  - a symlink cycle terminates, with `links_skipped` ≥ 1;
  - an unreadable subdirectory gives unknown. Skip that test when running as root, where permissions do not apply.
- Python 3.10 coverage in CI stays a follow-up; the reviewers are the CI today.
- **Amendment (round 6, after a Codex finding on 7851556):** the visited set is **per classpath root**, not global. Each
  root is walked in full under its own path, as the classpath names it, and `(st_dev, st_ino)` stops cycles only inside
  that root. Two roots that reach the same files both report them: discovery dedupes by namespace name, keeping the
  first project-visible path in classpath order, and the key lists each path as found. Regression test: classpath
  `/external:/project/src`, where `/project/src` is a symlink to `/external`, in both orders; namespaces are found and
  `status` is `ok` in both.

### Dangling symlinks (ks-6bu)

A symlink whose target does not exist is ABSENT, as it is to the JVM: the walk skips it and the census records it
in its detail as `dangling-link: <path relative to root>`. It never makes the census unknown. Every other
traversal error (permission denied, I/O error, a link that exists but cannot be read, a link loop) still gives
unknown with cause `source-unreadable`, and never a cached partial result. The per-root visited set and
`followlinks=True` still handle links to already visited directory inodes.

LOOP-BB-DANGLING-WARN-051 covers links found while resolving classpath entries and while walking source
directories. The receipt adds a sorted, deduplicated `dangling_links` array of paths relative to the project root
when any are present. The stderr warning and existing `detail` lines use those same paths, even on a cache hit.
The warning inventory is diagnostic and is excluded from `env_key` and `census_key`. A target that becomes
available affects `census_key` when its source or jar inputs become discoverable. The environment key continues
to bind parity to the declared classpath and runtime.

## P2a completeness contract (written after the third Codex rejection of #23, 2026-11-30)

Rounds 2 and 3 each found a way for a selected test to not run while the check reports a pass: first an empty
namespace, then a fixture that never calls its callback. This contract closes the whole class, and it is the
babashka form of the JVM's `required-complete?` rule (`src/kaocha/plugin/run_receipt.clj`).

- **Selected set:** before running, the runner computes the exact set of selected test vars, from the targets: every
  test var of a namespace target, or the named var of an `ns/var` target. A target that selects none is recorded as
  an empty target.
- **Executed set:** a var counts as executed only when clojure.test reports `:begin-test-var` for it. Use a `report`
  binding that wraps the default reporter, not the assertion counts.
- **Verdict:**
  1. any failure or error gives `fail` or `error`, as today;
  2. otherwise, if any target is empty or `selected − executed` is non-empty, the verdict is `unknown` with exit 2,
     `stage: "run"`, `cause: "selected-tests-not-executed"`, and the first 10 unexecuted vars or empty targets named;
  3. otherwise `pass`.
- A missing var keeps its existing `fail at focus`.
- **One check replaces the round-2 guard:** the per-target empty check becomes case "empty target" of this same rule.
  The zero-assertion guard stays as it is.
- **Tests:**
  - a `:once` fixture that omits its callback, alone and mixed with a passing namespace;
  - the same for an `:each` fixture;
  - an empty namespace mixed with a passing one;
  - all-pass, unchanged.

  Each must fail before the change.

## P2b fallback-drop contract (written after the third Codex rejection of #27, 2026-11-30)

Rounds 1 to 3 each found a gap in working out WHICH namespaces in one selection caused a fallback: caught errors,
JVM teardown errors, an earlier error lost behind a later crash. Most real checks name one namespace: all 13 of
Code Director's babashka-eligible replay checks did. So the drop decision no longer tracks namespaces individually.

- **The rule:** when an auto check falls back to the JVM for any reason (load failure, crash, timeout, caught runtime
  error, incomplete selection), and that same-call JVM check passes overall, drop **every namespace in the
  selection**, with reason `bb-fallback` and the fallback cause as a separate field. When the JVM check does not
  pass, drop nothing.
- **Why it is safe:** the list may shrink by itself and grows only through a passing parity run (rule 5). Dropping an
  innocent namespace costs one later parity run, never a wrong answer. Missing a guilty namespace costs repeated
  fallbacks.
- **What it removes:** the runner's per-namespace runtime-error accumulation and the active-namespace file used for
  drops. Keep the active file only if the timeout message needs it to name the stuck namespace.
- **Tests:**
  - an earlier runtime error, then a later crash, with the JVM passing: both namespaces dropped;
  - the same with the JVM failing: no drop;
  - a single-namespace error with the JVM passing: dropped;
  - a plain assertion failure: no fallback, no drop.

## P4 parity and opt-in (LOOP-BB-PARITY-046)

Parity refreshes the census for the pinned environment and checks each loadable
test namespace once on each runtime, excluding current-environment drops.
It requires complete per-test membership, verdict and assertion evidence from
both runtimes. A difference reports the test and drops its namespace. A limit
that leaves candidates unchecked cannot publish verification. A run with no
eligible candidates is unknown.

The local `.bb-first` marker defaults to `shadow` when no mode is specified.
Writing either `shadow` or `auto` requires a passing record for the canonical
project root and current environment. Both runtimes use their existing focused test runners.

Parity and opt-in accept the same explicit `--aliases` as a focused check.
Use that alias list for the census, both runtimes, and the verification lookup
(LOOP-CLI-INTERMIXED-056).
