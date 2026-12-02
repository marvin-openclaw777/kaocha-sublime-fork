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
