# Reap: identify a warm runner by its exact argv (ks-5ip)

Cites: LOOP-LIST-REAP-024 (unchanged), new LOOP-REAP-LAUNCH-SHAPE-032. Bead: ks-5ip.

## Problem

`runner_rows` (bin/sublime-loop) decides which processes `list` shows and `reap` may signal.
It parses **flattened `ps` text**. Flattened text has no argument boundaries: a space inside an
argument and a space between arguments look the same. Master works around this by demanding an
exact suffix (`… clojure.main -m kaocha-sublime.runner`) and rejecting any path that "looks
ambiguous". That fails closed, but it drifts: trailing args or a root with a space make a real
runner invisible. PR #11 loosened the text match twice and was rejected each time (CONFIRMED by
the reviewer): a decoy `clojure.main -m another.app kaocha-sublime.runner` and a
`--module=another.application/main` launch both entered the reap candidates. The reviewer named
the cause: *"Flattened ps output cannot establish argument boundaries."* A third text heuristic
would fail the same way. The fix changes the evidence, not the regex.

## Design

1. **Evidence source: the exact argv vector, from the kernel.** `ps` is still used for `pid`,
   `lstart`, `etime`, `rss`, `stat`, and as a cheap prefilter (flattened command contains
   `RUNNER_NS`). For each prefiltered pid, `read_argv(pid) -> (argv, env)`:
   - Linux: `/proc/<pid>/cmdline` and `/proc/<pid>/environ`, split on NUL.
   - macOS: `sysctl(CTL_KERN=1, KERN_PROCARGS2=49, pid)` via stdlib `ctypes`, buffer sized from
     `kern.argmax`: int32 argc, exec path, NUL padding, argc NUL-terminated args, then env.
     Require the exec-path basename `java`, and all argc strings NUL-terminated inside the
     returned length (else truncated → error). Prototyped here: spaces, empty args, `-Dx= y`
     survive; another user's pid gives EINVAL.
   - Other platforms, or any read error → no argv evidence (see 4 for what that means).
     Decode with `os.fsdecode`. The reader is injectable; tests feed argv directly.
2. **Bind argv to the ps row.** `' '.join(argv)` must equal the ps `command` text of the same
   pid, else `unverifiable` (catches the empty-argv[0] shift on macOS and pid reuse between
   reads). On Linux also bind start time to `/proc/<pid>/stat` field 22 (exact ticks, not
   1-second `lstart`) and signal through `os.pidfd_open` + `signal.pidfd_send_signal`.
   `still_same()` before each signal re-reads ps **and argv** (exec keeps pid and lstart but
   changes argv; Sol measured this) and compares pid, start, generation, root, idle_minutes.
3. **Parse argv the way the `java` launcher does** (pure `launch_shape(argv, env)`). The real
   exec line (clojure script, line 503): `java -XX:-OmitStackTraceInFastThrow $JAVA_OPTS
   <alias :jvm-opts> <-J opts> -Dclojure.basis=… -classpath CP clojure.main -m kaocha-sublime.runner`.
   - `basename(argv[0]) == 'java'`; env has no non-empty `JDK_JAVA_OPTIONS` (a dangling option
     there swallows the first argv token, so argv alone cannot prove the main class).
   - Walk tokens to the first one not starting with `-`: that is the main class. Before it:
     - **Refused anywhere before main, including as an option's value:** any token starting
       with `@` (argfile expansion), `-jar`, `-m`, `--module`, `--module=…`, `--source`,
       `--source=…`, `-d`/`--describe-module`.
     - Classpath: exactly one of `-cp X` / `-classpath X` / `--class-path X` /
       `--class-path=X`; its value is consumed as data.
     - Known two-token options consume one value: `-p`, `--module-path`,
       `--upgrade-module-path`, `--add-modules`, `--add-opens`, `--add-exports`,
       `--add-reads`, `--patch-module`, `--limit-modules`, `--enable-native-access`.
     - Single-token: `-D…`, `-X…`, `-ea`/`-da`/`-esa`/`-dsa`[`:…`], `-javaagent:`/
       `-agentlib:`/`-agentpath:`, `-server`, `-verbose[:…]`, `--enable-preview`, and any
       other `--name=value`.
     - Any other token, or argv ending before a main class: shape **unknown**.
   - Main class `== 'clojure.main'`, then exactly `-m`/`--main`, then exactly `RUNNER_NS`
     (equality, so `kaocha-sublime.runner2` fails). Later tokens are app args, ignored.
4. **Three outcomes, never two.** *Runner*: shape proven, so markers are read (5).
   *Unverifiable*: listed, never signalled: argv[0] is `java` and the adjacent tokens
   `clojure.main -m RUNNER_NS` appear, but the shape is unknown, refused, `JDK_JAVA_OPTIONS` is
   set, argv/env is unreadable, or the binding in 2 fails. This keeps a leaked JVM visible.
   *Not a runner*: not listed (e.g. the bash `clojure` wrapper, the make-classpath java).
5. **Markers come only from launcher options.** Exactly one `-Ddev.loop.generation=<uuid>`
   (full match), exactly one `-Ddev.loop.root=<absolute>`, at most one
   `-Ddev.loop.idle-minutes=[0-9]{1,6}`. Any order. Otherwise `unverifiable`. A root with
   spaces is now exact and therefore verifiable.
6. **In reap, only "gone" counts as gone.** `wait_for_exit` treats the process as exited only
   when ps shows no such pid or the read gives ESRCH/ProcessLookupError; any other argv/ps
   error raises → `unconfirmed`. A transient read error must never print `reaped`.
7. **Delete the text heuristics:** `REAP_OPTIONS`, the `' -classpath '` partition, the
   "ambiguous path" checks. The row shape and JSON receipt are unchanged (additive only).

## Non-goals and residual risk

- A same-user process can forge its own argv. That is the same threat model as `ps` today.
  `runner_disposition`'s generation, root, session and lock checks still gate every signal.
- On macOS a gap between `still_same()` and `kill()` remains (no pidfd). It is documented in
  a code comment.

## Tests (tests first; `test/test_sublime_loop.py`, linked from the new intent)

**Runner:**
- a golden argv built from the real exec line, with `$JAVA_OPTS` and alias `:jvm-opts`;
- trailing args;
- markers in a different order, with `-XX` and `-Dclojure.basis` interleaved;
- `--add-opens X` (two tokens) and `--sun-misc-unsafe-memory-access=allow`;
- `--main`; `--class-path=x`;
- a root containing spaces and ` -Dx`;
- a classpath value containing ` clojure.main -m kaocha-sublime.runner`.

**Unverifiable** (listed, zero signals):
- `--module=another.application/main`, `-m mod/main`, `--module x`, `-jar`, `--source 21`, `@args`, `-cp @f`;
- an unknown two-token option;
- `-cp` as the last token, or two `-cp`;
- `JDK_JAVA_OPTIONS` set;
- argv or env read raising PermissionError/OSError;
- the joined argv not matching the ps text;
- duplicate or malformed markers, a 7-digit idle value, or markers only after the main class.

**Not listed:**
- `clojure.main -m another.app kaocha-sublime.runner`;
- `kaocha-sublime.runner2`;
- argv[0] is not java;
- the bash wrapper and make-classpath argv;
- empty argv, or an empty argv[0].

**Reap:**
- an argv read error during `wait_for_exit` gives `unconfirmed`, not `reaped`;
- exec under the same pid (new argv) gives `skipped`.

**Native** (run on the current platform; Linux on Anvil, macOS on the laptop):
- `read_argv` on a live child with `['…', 'a b', '', '-Dx= y']` returns that argv exactly;
- a truncated macOS buffer gives an error.

**Existing tests:** update `test_non_java_and_ambiguous_markers_are_unverifiable` and
`test_native_ps_columns_match_runner_parser`. The PR states which cases move between
outcomes, and why.

## Intent (append to docs/intent/registry.edn)

`:LOOP-REAP-LAUNCH-SHAPE-032` — "When identifying warm runners for listing or reaping, the loop
shall read each candidate's exact argument vector from the kernel and accept it only when the
java launcher would run `clojure.main -m kaocha-sublime.runner` with each marker given once as a
launcher option; it shall never infer argument boundaries from flattened process text, and an
argument vector that cannot be read or proven shall leave the process listed as unverifiable and never signalled."
Misreadings: "The runner namespace anywhere in argv identifies a runner." "Trailing args make a
runner unverifiable." "Flattened ps text can prove an argument boundary."

## Pre-review (2026-11-29)

Fable: CHANGES, 8 findings, all folded in above (argfile, JDK_JAVA_OPTIONS, visible unverifiable, reap false "reaped", PROCARGS2 holes, Linux start binding, wrapper prefilter, tests). Sol: incomplete (provider content filter), partial findings folded in (exec keeps pid+lstart, bounded idle digits).
