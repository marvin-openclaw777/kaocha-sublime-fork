# A warm JVM grows on every reload because of Clojure's class cache, not the test runner

Date: 2026-11-29. Measured on Anvil by the forge@anvil seat (Part C of the JVM experiments).
Raw data on Anvil: `/var/tmp/mar0-expC/RESULTS.md`, `raw/`, `verification.json`.
Record: `~/handoffs/jvm-experiments-FINDINGS.md` on Anvil; `~/.local/state/watch-seat/jvm-experiments/` on the laptop.

## The question

Gene, 2026-11-29: "each reload leaks about 3 MB that is never given back ... is this a kaocha problem or clojure prolem?"

## The answer

It is Clojure. Kaocha only reloads a wider set of namespaces.

| Fact | Number |
|---|---|
| Setup | marvin-voice-remote at 6c7e5262, kaocha-sublime 5947713, Clojure 1.12.0, JDK 21.0.13 (JDK 27 similar), 9 boots, 1,800 reloads |
| Plain Clojure, `(require 'ns :reload)`, no test library | about 0.97 MiB of metaspace left per reload after two forced collections; about 30 loaders per reload |
| With clojure.test, tools.namespace, or the kaocha API | the same order |
| The full warm loop (reloads 24 namespaces) | 2.35 MiB per reload |
| Used metaspace, full loop | 274.57 MiB at reload 20; 1,031.00 MiB at reload 200, after two forced collections |
| Live `DynamicClassLoader`s at reload 200 | 94,418 |
| What the two forced collections unloaded | 562 classes, 2.63 MiB |
| The holder (heap dump, GC-root path) | static `clojure.lang.DynamicClassLoader.classCache` -> ConcurrentHashMap -> `SoftReference` -> generated class -> its old defining loader |
| Loaders alive only because of that cache | 7,035 of 10,492 sampled had no strong root |

Why they are not cleared: HotSpot keeps a softly reachable object for `SoftRefLRUPolicyMSPerMB` milliseconds per megabyte of free heap since its last access (default 1000). With free heap available that is, in practice, never. A full collection under memory pressure does clear them, which also explains the multi-second SerialGC full-collection pauses seen near the 512 MiB cap in Parts A2 and A3.

So it is a soft leak: reclaimable under pressure, not unbounded.

## The mitigation, tested

`-XX:SoftRefLRUPolicyMSPerMB=0` on a fresh JDK 21 full-loop boot:

| | Default | With the flag |
|---|---|---|
| Sampled metaspace peak over 200 reloads | 1,217 MiB | 299 MiB (75.4% lower) |
| Verdicts and assertion counts of all 200 checks | baseline | identical |

Not yet measured: the cost per check, and the effect on other soft-reference caches in the process. The seat judged it negligible; that is a judgment, not a number. Recycling the JVM at 20 reloads or 300 MiB costs about 0.41 s per check at the cutoff and is a fallback, not the fix.

Under babashka the growth does not exist: after 50 reload-and-run evals a bb nREPL held 127.6 MiB (Part D).

## Related discussion found (Clojurians Slack)

Gene searched Clojurians Slack for `SoftRefLRUPolicyMSPerMB` on 2026-11-29 and found one thread, in #off-topic, started 2024-02-07 by jpmonettas (author of FlowStorm):
https://clojurians.slack.com/archives/C03RZGPG3/p1707319586154649

Summary in our words (the thread is not copied here): he was using SoftReferences so FlowStorm's recorded values could be dropped when the heap runs low. The first full collection freed many, later ones freed fewer each time, and the process became very slow while many soft references remained. He tried `-XX:SoftRefLRUPolicyMSPerMB` on OpenJDK and Graal and saw similar behaviour. A reply pointed out that a count of SoftReference objects does not show they are only softly reachable, and suggested a heap dump to check for strong paths.

How it relates: a different problem. There, an application's own soft references were not being released under pressure. Here, Clojure's class cache holds soft references that never come under pressure. Both turn on when HotSpot clears soft references. That single search result is the only mention found; nobody in it connects the flag to reload growth or to `DynamicClassLoader.classCache`.

## Open

1. Is this a known property of `classCache`? Not yet searched: the Clojure issue tracker (ask.clojure.org, CLJ tickets), the mailing list, and Slack beyond that one search.
2. Per-check cost of the flag; any behaviour change in libraries that rely on soft references.
3. A question for the Clojure team (Gene: "that is definitely worth a question to Clojure team!"): would weak references, or dropping entries when a namespace is reloaded, make the default behave well without a flag? A two-paragraph draft is in the mayor's log for 2026-11-29; nothing has been posted.
4. kaocha-sublime: add the flag to the warm launcher once (2) is measured (bead to be opened by the seat).
