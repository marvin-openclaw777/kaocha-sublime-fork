# Lessons from Volley

* LOOP-BB-EXIT-063 pairs a process exit with a private result file. The child
  reports assertions across threads for the duration of one isolated check.
  Callbacks must finish before the test returns. The parent rejects missing or
  conflicting evidence. These checks remain advisory.
* LOOP-DYNAMIC-064 reads literal calls without running project code. Reverse
  reachability expands affected selection. Forward reachability expands warm
  reloads only inside the requested tree. Keep static ordering constraints
  when a runtime call closes a cycle. Computed targets cannot be inferred.
* LOOP-JOINED-065 routes raw thread assertions through the current test's
  reporter bindings during a serial probe. The test must join the callback.
  Late reports and concurrent test vars have no reliable owner.
* LOOP-DISPATCH-066 starts workers against one immutable manifest. Exclusive
  file creation assigns the next namespace, with no central JVM or shared
  receipt lock. A dead worker leaves missing evidence and fails the batch.
* LOOP-BATCH-067 uses the last available duration only to prioritize work.
  Workers get separate temp folders and receipt directories. The parent
  checks exits and every indexed result. This command never certifies a merge.
* LOOP-SLOTS-068 coordinates simultaneous batch launches with nonblocking
  file locks in the user's shared state directory. A full pool returns busy.
* LOOP-COMPUTED-069 treats a computed require as an edge from the caller
  to every possible changed namespace. Reachability still starts with the
  caller and its dependents, so unrelated tests stay out of the run.
* LOOP-LAZY-070 preserves optional loads. Read every literal edge for selection,
  but follow it for reload only when its target has already loaded. A dormant
  plugin may have side effects or dependencies absent from this classpath.
* LOOP-CANCEL-071 keeps a worker's slot locked for its lifetime. Each worker
  inherits just its own lock. Catchable cancellation stops and reaps process
  groups before releasing slots. If the launcher dies without cleanup, a live
  worker retains its own lock until exit.

### LOOP-THROUGH-080

Walk the source graph independently of the runtime's loaded set. Include
literal edges when deriving dependency order, then filter the ordered plan
to mandatory namespaces and live dependencies. The first call through a
dormant helper can now see an edited shared library without initializing the
helper during reload. Compare seeded mixed graphs against a fresh JVM.

### LOOP-VANISHED-081

A missing file drops out of the reload plan. At startup, record libraries
already loaded from local source folders. A project's user.clj can load
them before the first check. Compare the last known local namespace names
with today's scan before reload. If a missing name is
still loaded, return unknown and let the existing taint mechanism require
a clean JVM. A dormant optional library can disappear without a restart.
