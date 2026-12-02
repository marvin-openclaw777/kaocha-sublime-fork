# Shared source ratchets

Two exact per-file budgets keep global redefinitions and dynamic namespace
resolution from growing. The standalone `ratchet/` library depends on edamame,
not Kaocha, and works in JVM Clojure and Babashka.

Gene:

> Yes!! Redef ratchet! Love!!! Tell mayor about it -- we should roll out to all repos.

> Oh, that is a new ratchet! No require-resolve unless in list of exceptions!

The redefs budget counts `with-redefs`, `with-redefs-fn`, and `alter-var-root`.
The dynamic-resolve allowlist counts `requiring-resolve`, `ns-resolve`, and
`resolve`. Bare and `clojure.core/` symbols count, including var references,
quoted symbols and higher-order arguments. Strings, semicolon comments and `#_`
forms do not count. All preserved reader-conditional branches count once. Like
the original ratchets, `(comment ...)` is a read form, not a semicolon comment.
No source code is loaded or evaluated.
Symbols inside metadata maps count too. This is a syntactic counter: aliased
`clojure.core` calls such as `core/with-redefs` and calls through `:rename` are
not counted. Bare symbols in the require/rename declaration itself still count.

## Adoption in four steps

1. Add this alias to `deps.edn`, replacing `<sha>` with the chosen commit:

   ```clojure
   :ratchets
   {:extra-deps
    {io.github.realgenekim/kaocha-sublime {:git/sha "<sha>" :deps/root "ratchet"}}
    :extra-paths ["test"]}
   ```

2. Run `/path/to/kaocha-sublime/bin/ratchet-init --root <repo>` to inspect counts,
   then add `--write` to create the two data files and consumer test namespace.
   Review each generated `:kind :debt` reason and replace it with a real reason
   or remove the use. It never edits `deps.edn` or `.clj-kondo/config.edn`, never
   loads repo code.
   Existing data or test files cause exit 2 with `ratchet-init/exists`; parse
   errors are listed and also cause exit 2 without writing.

3. Include the generated test namespace in your test runner (or add this exact
   template, replacing `<repo>`). Run with your test alias plus `:ratchets`:

   ```clojure
   (ns <repo>.ratchets-test
     (:require [clojure.test :refer [deftest is]] [kaocha-sublime.ratchet :as r]))
   (deftest with-redefs-never-grow (r/is-ratchet-green :redefs "."))
   (deftest dynamic-resolve-only-on-allowlist (r/is-ratchet-green :dynamic-resolve "."))
   ```

4. Import editor lint configuration:

   ```sh
   ~/bin/clj-kondo --copy-configs --dependencies --lint "$(clojure -Spath -A:ratchets)"
   ```

   The export is `io.github.realgenekim/kaocha-sublime-ratchet`. Merge the
   generator's namespace exceptions into `.clj-kondo/config.edn`:

   ```clojure
   {:config-in-ns
    {my-app.runtime-boundary {:linters {:discouraged-var {:level :off}}}}}
   ```

   The export covers dynamic-resolution vars. This disables all discouraged-var feedback in the
   named namespace. The exact-count test remains the gate; lint is editor feedback.

## Data and lowering the baseline

The existing Marvin shapes are unchanged:

```clojure
;; quality/with-redefs/baseline.edn
{"test/my_app/core_test.clj" 2}
;; quality/requiring-resolve/allowlist.edn
{"src/my_app/runtime_boundary.clj" {:max 1 :kind :boundary :reason "Optional JVM-only dependency."}}
```

A new file or a higher count fails. A lower count also fails and reports
`Lower it to N`: change that file's integer or `:max` to N, or remove an entry
that reaches zero. This locks in each removal. Prefer passing effect
implementations into pure tests and using a top-level `(:require ...)`.

By default, scan `src`, `test`, `dev`, `bb-src` for `.clj`, `.cljc`, `.cljs`,
and `.bb`. Optional **metadata on either data map** configures directories and
exact relative-path exclusions without changing its entries:

```clojure
^{:dirs ["src" "test"]
  :exclude ["test/my_app/ratchet_fixtures_test.clj"]}
{"test/my_app/core_test.clj" 2}
```

Only exclude files whose symbols are fixtures. Paths use forward slashes relative
to the repo root. `--dirs src,test` persists the selected directories as metadata
in both generated maps, so a newly initialized repo is green with that scan scope.
Source and data files are read as UTF-8. Symlinked directories are skipped.
Missing directories explicitly selected in data metadata or `check` options fail
the check. Missing default directories are allowed if at least one source file
is scanned. Zero scanned files always fails with guidance to check `:root` and `:dirs`.

Programmatic overrides:

```clojure
(r/check {:root "." :ratchet :redefs :data-file "quality/custom.edn"
          :dirs ["src" "test"] :exclude ["test/my_app/fixtures.clj"]})
```

`check` returns `:ok?`, `:found`, `:verdicts`, and `:parse-errors`, including on
configuration errors. `scan` returns a sorted count map, with `:parse-errors`
and `:scanned-files` in map metadata;
callers using `scan` directly must inspect those errors. `check` fails on them.

## Read-only inventory

```sh
bin/ratchet-init --root <repo> --json
bin/ratchet-census <repo> <another-repo>
bb ratchet-selftest
```

Init always prints `repo=... redef_files=... redef_uses=... resolve_files=...
resolve_uses=...`. `--json` additionally prints one JSON object with counts,
per-file maps, output paths, `parse_errors`, and `parse_error_files`. Without
`--write`, files are only listed as `would-write`. Census prints TSV columns
`repo`, `origin_url`, `head_sha`, `redef_files`, `redef_uses`, `resolve_files`,
`resolve_uses`, `parse_errors`, `error`; missing Git metadata, Git failures, and
an unavailable Git executable yield `-`. URL userinfo is stripped from origins;
scp-style `git@github.com:path` origins are preserved. Neither tool writes in
inventory mode. Census reports parse-error details on stderr. It prints every
requested row and exits 1 if any root is nonexistent or not a directory (an
`error` row), or any row has parse errors; otherwise it exits 0. Successful rows
have `-` in the `error` column.

Initialization checks every output target for overwrite conflicts before creating
anything. It prints `write <path>` only after that file has been successfully
written. The CLI is Babashka-only under `ratchet/bb`; the JVM library classpath
contains `ratchet/src` and `ratchet/resources`.
