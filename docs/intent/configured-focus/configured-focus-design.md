# Configured Kaocha suites and hooks in focused checks

Implements LOOP-KAOCHA-SELECTION-057 and LOOP-KAOCHA-HOOKS-058.

The warm JVM loads the repository's Kaocha config and retains its plugin chain.
It adds the probe plugins and places the receipt plugin last so the receipt
includes changes made by project plugins. The probe continues to request a
non-fail-fast run. Callers of the probe API can still select a single suite.

Kaocha discovers suites and applies the configured filters. The probe then
applies the requested IDs to that filtered plan using Kaocha's filter. A
configured focus-metadata rule can depend on keys found elsewhere in the plan,
so those checks allow Kaocha to load the other configured namespaces during
discovery. Before discovery, the probe reloads the requested namespaces in
dependency order. A target with no loadable namespace resource remains in the
focus selection so that Kaocha can identify it as unmatched.

The receipt records the configured suites that selected each target and the
suites with no selected tests. A pass requires at least one eligible test for
each target and a completed result for each selected suite and test pair. An
exception that escapes test execution gives a failed check. Errors before
execution starts retain the probe's unknown verdict. Without a completed run
the launcher retains its existing taint and restart behavior.
