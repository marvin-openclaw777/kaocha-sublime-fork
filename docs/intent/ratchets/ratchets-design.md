# Shared fleet ratchets

Implements RATCHET-REDEFS-NEVER-GROW-060 and
RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061 under the HLD's never-false-green tenet.

One edamame reader preserves every conditional branch and walks symbols, not
text. A sorted scan map carries parse errors as metadata; check turns those into
failures. Exact budgets reject growth, new files, and drops until data is lowered.
The existing plain path maps remain compatible. Optional EDN map metadata holds
:dirs and :exclude; callers can override these and :data-file in check options.

The library depends only on edamame and Clojure. The bb CLI uses the same scan
and check implementation, never loads consumer code, and refuses writes on parse
errors or existing output files. Initialization infers a namespace from source
forms (falling back to the directory name), and writes only the two data files
and a tiny test namespace. Census shares the in-process inventory function.
Lint exports provide editor feedback; exact tests remain the gate.

Three review rounds exposed more uncontrolled directory states: missing, misspelled,
empty and symlinked, with submodules and generated trees next. The closed alternative
is to never walk directories. Git is the sole source of truth for the file set:
tracked plus untracked, excluding ignored files, relative to the selected root.
Checks, initialization and census share validation of the git-listed file set:
non-repositories, Git failures, empty scans and explicitly selected dirs with no
matches fail before any writes. Git-listed links and gitlinks are reported and
skipped, without following targets or recursing into submodules. Source is UTF-8;
symbol traversal includes metadata and locals with matching names.
Extension pathspecs select source files; a separate Git index listing reports
links and gitlinks under the root even when their names have no Clojure extension.
Core aliases and renamed vars remain outside this syntactic counter's coverage.
The bb-only CLI lives outside the JVM classpath. Initialization preflights every
destination before writes and reports each write only after success. Census strips
URL userinfo, query strings and fragments, tolerates unavailable origin metadata,
and prints every root's row while
returning failure for invalid roots or parse errors.
