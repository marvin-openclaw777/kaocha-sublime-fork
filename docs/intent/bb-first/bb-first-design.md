# The babashka-first loop (design)

Cites: new LOOP-BB-CENSUS-040 (P1). Later pieces add LOOP-BB-PIN (rule 4, lands with P2), LOOP-BB-AUTHORITY
(rule 2, P2) and LOOP-BB-SHRINK (rule 5, P2/P4); numbers are assigned when they land.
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
   - later `verified.json` (P4) and `dropped.jsonl` (append-only, P2/P4; appending needs no runner lock).
4. **Two keys.**
   - `env_key`: sha256 over deps.edn bytes, the alias string, the bb version number, the classpath text, and
     `BB_SCHEMA` (a constant bumped whenever the census or parity logic changes).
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
   - **verified** = written only by a passing parity run (P4) for the current `env_key`. Schema:
     `{"env_key": "...", "bb_version": "...", "namespaces": ["a.b-test", ...], "at": "..."}`.
   - **dropped** = one JSON line per event: `{"ns", "reason", "at", "env_key"}`.
   - `auto` serves verified minus dropped. `--runtime bb` serves any candidate with the banner. Parity's input is all
     candidates, dropped included, and only a parity pass for a namespace clears its drop.
   - **opt-in:** the committed file `<root>/.bb-first` holding `auto`, written by `sublime-loop bb-opt-in` (P4), which
     refuses without a verified list for the current `env_key`.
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
