# Shared fleet ratchets

Implements RATCHET-REDEFS-NEVER-GROW-060 and
RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061 under the HLD's never-false-green tenet.

The [one-page review decision](https://github.com/realgenekim/kaocha-sublime/pull/44#issuecomment-7344333344)
closes the uncontrolled filesystem boundary: index-only reads and print-only init
(options b+c). Git supplies modes, stages, paths and blob IDs via `ls-files -s -z`;
one `cat-file --batch` process reads each scan's UTF-8 blobs. Data maps also come
from the index. No worktree source or configuration is read. Links and gitlinks
are reported repo-wide and skipped.

Counts and verdicts come only from the git index. The untracked line in census and init is git's own advisory listing.

Unmerged entries, Git failures, non-repositories, empty indexed
scans and explicit dirs without indexed matches fail centrally.

One edamame reader preserves every conditional branch and walks symbols, including
metadata and matching locals. Core aliases and renamed calls remain outside this
syntactic counter. Parse errors fail checks. Exact budgets reject new files, growth
and drops until data is lowered. Plain path maps remain compatible; map metadata
can configure :dirs and :exclude, with programmatic overrides.

The library depends on edamame and Clojure. The bb-only CLI prints two EDN blocks;
`--only redefs|resolve` selects one for redirection. Consumer test templates, the deps
alias, kondo exceptions and counts go to stderr. There is no writer or preflight.
Git children use a fixed environment allowlist and disable replacement objects, lazy fetch, optional locks and fsmonitor. Paths and contents require strict UTF-8. Blob sizes are checked before streaming bodies; blobs over 4 MiB fail closed. Directory scopes normalize dot prefixes. Placeholder reasons
are allowed for debt but cannot justify a boundary.
Census shares inventory and validation, appends untracked and skipped-submodule counts to its TSV,
redacts origin credentials and reports every row before returning failure for errors.
Lint exports are editor feedback; exact tests remain the gate.
