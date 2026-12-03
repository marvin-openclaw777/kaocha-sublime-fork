# Shared source ratchets

## Trust boundary

- **Purpose:** stop accidental growth of with-redefs and dynamic resolves in repositories we own. It is a ratchet, not a security control.
- **Trusted:** the repository's own git objects, and the machine it runs on (a developer seat or our CI runner).
- **Defended against:** accidents. Each one has a single defined outcome, from one place:
  - **Fail the check:** a misspelled or missing directory, an empty scan, a non-UTF-8 name or content, a parse error, a repository that is not git.
  - **Reported, not counted:** a symlink or a submodule. These are not this repository's source, so census and the scan metadata list them and the count stays as it was.
  - **Not counted until staged:** an unstaged or untracked file. The ratchet measures what is staged or committed, so the file is caught at `git add` and in CI. Census and init list untracked files as advisory.
- **Not defended against, by design:** a person or process deliberately defeating it. Examples: a crafted git environment, replace refs, editing the baseline, renaming the var through an alias. The control for deliberate change is code review of the diff, where a baseline edit is visible.
- **`ratchet-init` writes nothing:** it only prints. A test holds it to that.

The standalone JVM/Babashka library counts bare and `clojure.core/` symbols: `with-redefs`, `with-redefs-fn`, `alter-var-root`, `requiring-resolve`, `ns-resolve`, and `resolve`. It includes quotes, var references, metadata and every reader-conditional branch, but excludes strings, comments and discarded forms. Exact per-file budgets reject growth and drops until adjusted; dynamic resolution requires reasons (init placeholders justify debt, never boundaries). It reads Git-index blobs without evaluating code: it measures what is staged or committed; a new unstaged file is caught at git add and in CI, not before. Untracked paths, skipped links and submodules are reported; parse errors fail.

Each test-helper run prints the scanned-file summary and every skipped symlink, submodule and untracked path (or listing failure), so a tree leaving the gate is visible in CI logs. `ratchet-init` prints only the summary line and any listing failure (to stderr).

Known limits:
- Symbol-name counting includes locals named `resolve`.
- Aliased core calls and `:rename` calls are not counted; matching declaration symbols are.
- `find-var`, `intern` and `cljs.core` are not counted.
- Root-level files like `build.clj` count only if a scan dir covers them (defaults: `src`, `test`, `dev`, `bb-src`).
- Sparse checkouts still count indexed blobs, including files absent from the worktree.

1. Add a `deps.edn` alias, replacing `<sha>`:
   ```clojure
   :ratchets {:extra-deps {io.github.realgenekim/kaocha-sublime-ratchet
                          {:git/url "https://github.com/realgenekim/kaocha-sublime"
                           :git/sha "<sha>" :deps/root "ratchet"}}
              :extra-paths ["test"]}
   ```
2. Stage source, redirect init blocks into files, review debt reasons, then `git add`:
   ```sh
   git add src test
   mkdir -p quality/with-redefs quality/requiring-resolve
   /path/to/kaocha-sublime/bin/ratchet-init --root . --only redefs > quality/with-redefs/baseline.edn
   /path/to/kaocha-sublime/bin/ratchet-init --root . --only resolve > quality/requiring-resolve/allowlist.edn
   git add quality/with-redefs/baseline.edn quality/requiring-resolve/allowlist.edn
   ```
3. Add the printed test namespace to your runner; run with your test alias plus `:ratchets`:
   ```clojure
   (ns my-app.ratchets-test
     (:require [clojure.test :refer [deftest]] [kaocha-sublime.ratchet :as r]))
   (deftest with-redefs-never-grow (r/is-ratchet-green :redefs "."))
   (deftest dynamic-resolve-only-on-allowlist (r/is-ratchet-green :dynamic-resolve "."))
   ```
4. Copy kondo configs and merge init's printed `:config-in-ns` exceptions into `.clj-kondo/config.edn`:
   ```sh
   ~/bin/clj-kondo --copy-configs --dependencies --lint "$(clojure -Spath -A:ratchets)"
   ```
   The export is `:error` level; adopt it in the same PR as the allowlist. Namespace exceptions disable discouraged-var feedback there; tests remain the gate.

Census: `bin/ratchet-census <repo> <another-repo>` prints TSV with redacted origins and counts; `skipped_submodules` is the last column.
Every requested row is printed; scan/parse errors exit 1, otherwise 0. No roots prints usage to stderr and exits 2.
Missing origin or HEAD is `-`; parse details and untracked paths go to stderr. Link and submodule columns are counts.

Counts and verdicts come only from the git index. The untracked line in census and init is git's own advisory listing. Advisory failures do not affect exit codes. Paths and blob contents must be valid UTF-8; blobs over 4 MiB and missing objects fail the scan. Use `--dirs .` to include root-level files.

Census prints `error` in the untracked column when the advisory listing fails,
with a `ratchet-census/untracked-error` reason on stderr; this does not change
its exit status. Every TSV field escapes backslash, tab, newline and carriage
return as `\\`, `\t`, `\n` and `\r`, respectively.
