# Direction: a babashka-first test loop

Date: 2026-11-29. Status: a direction being tried, not a decision to switch. Gene said go on the
plan that evening ("go!  holy cow!!!"). Nothing here changes what a repository does until it opts in.

## Where this came from

kaocha-sublime exists to make a Clojure check take seconds: a warm JVM that reloads and runs focused
tests. A week of experiments on Anvil asked how to make that loop faster. They found something else:
**the loop was already fast enough. The scarce thing is memory and the number of JVMs.**

Gene, on reading the results: "The more I think about this, even ahead of your explanation, the more
I'm surprised and liking it!" His two questions set the constraints: "to what extent can our tests be
run in babashka without rewriting everything?" and "can we do it without rewriting deps.edn, kaocha
configs, etc?"

## The evidence (Anvil, marvin-voice-remote, JDK 21, 2026-11-28 and 29)

| Finding | Number |
|---|---|
| One warm JVM, idle | about 1 GB |
| JDK 21 vs 25 vs 27, warm check | 2.01 / 2.00 / 1.95 s: version barely matters |
| Lighter compiler (C1 only) | 53% slower per check |
| SerialGC | multi-second pauses in 5 of 5 boots |
| Growth per reload | about 2.9 MiB, held by Clojure 1.12.0's class cache (see the observation of the same date) |
| `-XX:SoftRefLRUPolicyMSPerMB=0` | check median 2.02 s vs 2.41 s (16% faster); 169 vs 964 MiB after 100 reloads; identical verdicts |
| Tests that run in stock babashka, unchanged | 304 of 686 (44%); 407 (59%) with a babashka that bundles data.json |
| Verdict or assertion-count disagreements, babashka vs JVM | 0 in 12,097 assertions |
| Cold focused check in babashka | 0.17 s, nothing held afterwards |
| CPU-heavy tests in babashka | 4.5 to 8.4 times slower |
| Agents: 3 loop speeds (1.6 s / 16 s / 30 s per check) | same 2 of 5 tasks solved in each; about 3 checks a task; 169 / 190 / 203 s end to end |

Limits of this evidence: one application; all of it measured on a 16-core server, and the one
cross-machine comparison (bare JVM launch time) did not reproduce on the laptop; the agent test used
five tasks, one model, and no task of middling difficulty, so it cannot show that speed is useless.

## The idea

```text
test-focus some.namespace-test
          |
   loads in babashka?   (a generated list, never hand-kept)
      |            |
     yes           no
      |            |
 babashka, cold    warm JVM, started only when first needed
   0.17 s            about 2 s, about 1 GB held
      +---- a parity run compares every shared test. The JVM is the authority. ----+
```

A session whose checks all load in babashka never starts a JVM.

## Five rules

1. **No rewriting.** A project's `deps.edn`, its Kaocha config and its test files are not edited.
   What babashka needs (a `bb.edn` that points at the project's own `deps.edn`; the list of loadable
   namespaces) is generated into a cache folder that is not committed. A project commits two things
   only: a pinned babashka version and an opt-in setting.
2. **The JVM is the only authority.** A check answered by babashka says so on its first line. No merge
   gate may accept a babashka-only result.
3. **Off by default.** A repository opts in, and only after its parity run passes.
4. **One pinned babashka version per repository.** A different installed version is refused with the
   install line. The one real bug so far was version drift: a JSON library present in one babashka
   version and absent in another.
5. **The list shrinks by itself and grows only through a passing parity run.** A namespace that ever
   disagrees between the runtimes is dropped and reported.

Kaocha itself does not run in babashka. The babashka path runs plain `clojure.test`. Kaocha plugins
and hooks exist only on the JVM path.

## The pieces

| Piece | What | Pull request |
|---|---|---|
| Census | Per repository: which namespaces and tests load, and the first cause for each that does not | merged: #19, with a fix in #24 |
| Router | `test-focus --runtime auto\|bb\|jvm\|shadow`; the first line names the runtime and why | in review: #23 (running a check in babashka); auto routing next |
| Lazy JVM | No warm JVM until a check needs one | not started |
| Parity | Both runtimes on every listed test; any difference in membership, verdict or assertion count fails | not started |
| Shadow mode | The JVM answers as today; babashka runs the same check in the background and the comparison is logged. Real testing with no risk. | built, opens after #23 |
| Replay | Past real checks run through the router, to measure on a real workload | built, opens after #23 |
| Stats | Checks served by each runtime, JVM starts avoided, memory not held, disagreements | merged: #22 |

Already merged or landing with this: warm JVMs stop after 15 idle minutes (any use resets the timer;
a running check is never interrupted); one check is stopped after 15 minutes; the soft-reference
flag is on by default for warm test JVMs.

## How it is being tested

- **Shadow mode on Anvil first,** on the repositories the builders are working in.
- **Replay of real checks.** 209 focused test calls from the seats' last eight days were extracted
  from session history (time, folder, namespace names only): 152 in code-directory-cluster, 22 in
  social-media-writer, 1 in marvin-voice-remote. So the workload that matters is Code Director's,
  not the application the measurements were made on. A census of every Clojure repository was ordered
  the same night.
- A repository moves from shadow to auto only on its own numbers.

## What five models said, asked independently

All five: JVM tuning is finished; the defaults are JDK 21, the full tiered compiler, G1, a 768 MB
heap cap and the soft-reference flag (development and test JVMs only, not production); two runtimes
are sound if the JVM stays the only authority; new command-line tools belong in babashka unless they
need a database driver, native code or sustained CPU.

Where they disagreed:
- Porting a server to babashka: four accept it for a small single-user server; one objects that
  runtime-conditional code spreads through a codebase and should be done only if it will be deployed.
- Whether an agent should have a warm JVM at all: one says no; one says a short lease while editing;
  three say unproven.
- How many warm JVMs a laptop should allow: two, three or four.

Their new ideas, for later: make this tool the router (this document); run laptop agents' checks on a
server's warm pool; a checkpointed JVM restored per session; prewarm on first edit; structured
failure output for agents.

## Open questions

1. What share of real checks would babashka serve in the repositories that are actually tested most?
2. Does shadow mode ever find a verdict disagreement that is not a version difference?
3. Is a seconds-fast loop worth its memory for agents? A follow-up experiment with tasks solved about
   half the time is planned.
4. Do the measurements hold on the laptop?
5. If the share is low somewhere, what one change raises it most (a database seam; one import moved
   behind a JVM-only namespace)?

## Sources

- The experiment record: Anvil `~/handoffs/jvm-experiments-FINDINGS.md`; laptop
  `~/.local/state/watch-seat/jvm-experiments/`.
- The observation of the same date: the class cache and the soft-reference flag.
- The five answers and their synthesis: laptop `~/.local/state/watch-seat/fleet-jvm-2026-11-29/`.
- The plan as ordered: laptop `~/.local/state/watch-seat/orders/kao0-bb-first-loop.md` and
  `kao0-bb-shadow-and-replay.md`.
