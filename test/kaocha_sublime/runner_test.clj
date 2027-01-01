(ns kaocha-sublime.runner-test
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [clojure.test :refer [deftest is testing]]
            [clojure.tools.namespace.track :as track]
            [kaocha-sublime.dynamic :as dynamic]
            [kaocha-sublime.reload :as reload]
            [kaocha-sublime.runner :as runner]))

(defn- var-node
  "A test var node shaped like Kaocha's result tree."
  [id events & [output]]
  (cond-> {:kaocha.testable/id id
           :kaocha.testable/type :kaocha.type/var
           :kaocha.testable/meta {:file "kaocha_sublime/runner_test.clj" :line 1}
           :kaocha.testable/events events}
    output (assoc :kaocha.plugin.capture-output/output output)))

(defn- result [& vars]
  {:kaocha.result/tests
   [{:kaocha.testable/id :unit
     :kaocha.result/tests [{:kaocha.testable/id :demo.core-test
                            :kaocha.testable/type :kaocha.type/ns
                            :kaocha.result/tests (vec vars)}]}]})

(def equality-fail
  ;; What clojure.test reports for (is (= {:a 1} {:a 2}) "maps match") in (testing "outer" (testing "inner" ...)).
  {:type :fail :message "maps match" :file "test/kaocha_sublime/runner_test.clj" :line 7
   :testing-contexts (list "inner" "outer")
   :expected '(= {:a 1} {:a 2}) :actual (list 'not (list '= {:a 1} {:a 2}))})

;; INTENT-TEST: LOOP-FAILURE-DETAILS-001
(deftest each-failure-names-its-var-location-message-values-and-output
  (let [{:keys [failures failures-omitted]}
        (runner/failure-details
         (result (var-node :demo.core-test/passes [{:type :pass}] "noise\n")
                 (var-node :demo.core-test/adds [{:type :pass} equality-fail] "timing: 42 ms\nwarn\n")))]
    (is (= 0 failures-omitted))
    (is (= [{:kind "fail" :test "demo.core-test/adds"
             :at "test/kaocha_sublime/runner_test.clj:7"
             :file "test/kaocha_sublime/runner_test.clj" :line 7
             :message "maps match" :context "outer > inner"
             :expr "(= {:a 1} {:a 2})" :expected "{:a 1}" :actual "{:a 2}"
             :output "timing: 42 ms\nwarn\n"}]
           failures)
        "only failing assertions appear; equality shows the evaluated values")
    (is (= [:kind :test :at :file :line :message :context :expr :expected :actual :output]
           (keys (first failures)))
        "a stable, readable key order")))

;; INTENT-TEST: LOOP-FAILURE-DETAILS-001
(deftest an-error-shows-class-message-data-cause-and-the-throwing-frame
  (let [t (ex-info "boom" {:x 1} (IllegalStateException. "root cause"))
        entry (first (:failures (runner/failure-details
                                 (result (var-node :demo.core-test/throws
                                                   [{:type :error :message "Uncaught exception, not in assertion."
                                                     :expected nil :actual t}])))))]
    (is (= "error" (:kind entry)))
    (is (str/starts-with? (:actual entry)
                          "clojure.lang.ExceptionInfo: boom {:x 1} | caused by java.lang.IllegalStateException: root cause"))
    (is (re-find #"\| at kaocha-sublime\.runner-test/" (:actual entry))
        "the first frame outside clojure/java/kaocha is the test code, demunged")
    (is (not (contains? entry :expr)) "an uncaught error has no assertion form")
    (is (= "test/kaocha_sublime/runner_test.clj:1" (:at entry))
        "with no event location, the var's classpath file resolves under the root")))

;; INTENT-TEST: LOOP-FAILURE-DETAILS-001
(deftest failure-details-are-bounded
  (let [huge (apply str (repeat 5000 "x"))
        output (str (apply str (repeat 3000 "-")) "LAST LINE\n")
        fails (for [i (range 13)]
                (var-node (keyword "demo.core-test" (str "t" i))
                          [{:type :fail :message huge :expected (list '= 1 '(range))
                            :actual (list 'not (list '= huge (range)))}]
                          output))
        {:keys [failures failures-omitted]} (runner/failure-details (apply result fails))
        entry (first failures)]
    (is (= runner/failure-limit (count failures)))
    (is (= (- 13 runner/failure-limit) failures-omitted))
    (testing "values are cut at value-limit, an infinite seq does not hang"
      (doseq [k [:message :expected :actual]]
        (is (<= (count (get entry k)) (+ runner/value-limit 3)) (name k)))
      (is (str/ends-with? (:expected entry) "...") "the 5000-char value is cut")
      (is (str/ends-with? (:actual entry) "39 ...)") "an infinite seq prints its first 40 items"))
    (testing "output keeps its END, where the last thing printed is"
      (is (<= (count (:output entry)) (+ runner/output-limit 3)))
      (is (str/ends-with? (:output entry) "LAST LINE\n"))
      (is (str/starts-with? (:output entry) "...")))
    (is (str/starts-with? (runner/bounded-pr-str (reify Object (toString [_] (throw (Exception. "no")))))
                          "<unprintable ")
        "a value whose printing throws never breaks the receipt")))

;; INTENT-TEST: LOOP-FAILURE-DETAILS-001
(deftest a-passing-tree-has-no-failures
  (is (= {:failures [] :failures-omitted 0}
         (runner/failure-details (result (var-node :demo.core-test/ok [{:type :pass}]))))))

;; INTENT-TEST: LOOP-VAR-FOCUS-002
(deftest a-var-target-reloads-its-namespace-and-a-missing-var-is-named
  (let [r (runner/check! ["kaocha-sublime.runner-fixture/absent"
                          "kaocha-sublime.runner-fixture/not-a-test"
                          "kaocha-sublime.runner-fixture/present"])]
    (is (= "fail" (:status r)))
    (is (= "focus" (:stage r)) "refused before any test runs, after a complete reload")
    (is (= "no such test var: kaocha-sublime.runner-fixture/absent, kaocha-sublime.runner-fixture/not-a-test"
           (:error r))
        "a non-test var is as wrong as an absent one; a real test var is not named")
    (is (= ["kaocha-sublime.runner-fixture"] (:reload-targets r))
        "the var's namespace is the reload root, exactly as if the namespace were named")
    (is (nil? (:counts r)) "nothing ran")))

;; INTENT-TEST: LOOP-FAILURE-DETAILS-001
(deftest kaocha-failure-types-and-bare-stack-files-still-explain-themselves
  (let [[zero error] (:failures (runner/failure-details
                                 (result (var-node :demo.core-test/empty
                                                   [{:type :kaocha.type.var/zero-assertions}])
                                         (var-node :demo.core-test/throws
                                                   [{:type :error :file "runner.clj" :line 9
                                                     :actual (Exception. "x")}]))))]
    (is (= "Test ran without assertions. Did you forget an (is ...)?" (:message zero)))
    (is (= "src/kaocha_sublime/runner.clj:9" (:at error))
        "a bare stack-frame file name resolves to the one source file with that name")))

;; INTENT-TEST: LOOP-RELOAD-FAILURE-005
(deftest a-reload-syntax-error-is-reported-and-the-next-reload-repairs-it
  ;; A transient source file under test/ (deleted in finally, so a warm check's
  ;; before/after source fingerprint is unchanged). The target names an absent var, so
  ;; each check stops at the focus refusal after a complete reload: no nested Kaocha run.
  (let [f (io/file "test/kaocha_sublime/reload_fixture.clj")
        target ["kaocha-sublime.reload-fixture/absent"]
        value #(deref (resolve 'kaocha-sublime.reload-fixture/value))]
    (try
      (spit f "(ns kaocha-sublime.reload-fixture)\n(def value 1)\n")
      (is (= "focus" (:stage (runner/check! target))) "the clean namespace loads")
      (is (= 1 (value)))
      (spit f "(ns kaocha-sublime.reload-fixture)\n(def value 2)\n(def broken (\n")
      (let [r (runner/check! target)
            failure (:reload-failure r)]
        (is (= "fail" (:status r)) "a failed reload is never a pass")
        (is (= "reload" (:stage r)))
        (is (nil? (:counts r)) "nothing ran")
        (is (true? (:jvm-usable r)) "one bad namespace does not make the JVM unusable")
        (is (= {:namespace "kaocha-sublime.reload-fixture"
                :at "test/kaocha_sublime/reload_fixture.clj:4"
                :file "test/kaocha_sublime/reload_fixture.clj" :line 4 :phase "read-source"}
               (select-keys failure [:namespace :at :file :line :phase])))
        (is (str/includes? (:message failure) "EOF while reading"))
        (is (= "reload of kaocha-sublime.reload-fixture failed at test/kaocha_sublime/reload_fixture.clj:4: "
               (subs (:error r) 0 (- (count (:error r)) (count (:message failure))))))
        (is (= [{:kind "load" :test "kaocha-sublime.reload-fixture"
                 :at "test/kaocha_sublime/reload_fixture.clj:4"}]
               (mapv #(select-keys % [:kind :test :at]) (:failures r))))
        (is (= ["kaocha-sublime.reload-fixture"] (:not-reloaded r))))
      (spit f "(ns kaocha-sublime.reload-fixture)\n(def value 3)\n")
      (let [r (runner/check! target)]
        (is (= "focus" (:stage r)) "the next check reloads the closure again")
        (is (nil? (:reload-failure r)))
        (is (= 3 (value)) "and the stale namespace is repaired in the same JVM"))
      (finally
        (.delete f)
        (remove-ns 'kaocha-sublime.reload-fixture)))))

;; INTENT-TEST: LOOP-RELOAD-FAILURE-005
(deftest only-a-vm-error-makes-the-jvm-unusable
  (is (runner/jvm-usable? (ex-info "Syntax error" {} (RuntimeException. "EOF"))))
  (is (not (runner/jvm-usable? (RuntimeException. "load" (OutOfMemoryError. "heap")))))
  (is (not (runner/jvm-usable? (StackOverflowError.)))))

;; ---------------------------------------------------------------- ks-216 timings

(defn- timed-node [id nanos counts & [skip?]]
  (cond-> (merge {:kaocha.testable/id id :kaocha.testable/type :kaocha.type/var}
                 (when nanos {:kaocha.plugin.profiling/duration nanos})
                 counts)
    skip? (assoc :kaocha.testable/skip true)))

;; INTENT-TEST: LOOP-RECEIPT-LOAD-SLOWEST-006
(deftest test-timings-name-each-var-with-its-duration-and-outcome
  (let [tree (result (timed-node :demo.core-test/quick 1234567 {:kaocha.result/pass 1})
                     (timed-node :demo.core-test/slow 812400000 {:kaocha.result/pass 1 :kaocha.result/fail 1})
                     (timed-node :demo.core-test/boom 5000000 {:kaocha.result/error 1})
                     (timed-node :demo.core-test/later 2000000 {:kaocha.result/pending 1})
                     (timed-node :demo.core-test/skipped 9000000000 {} true)
                     (timed-node :demo.core-test/untimed nil {:kaocha.result/pass 1}))
        timings (runner/test-timings tree)]
    (is (= [{:test "demo.core-test/quick" :ms 1.2 :outcome "pass"}
            {:test "demo.core-test/slow" :ms 812.4 :outcome "fail"}
            {:test "demo.core-test/boom" :ms 5.0 :outcome "error"}
            {:test "demo.core-test/later" :ms 2.0 :outcome "pending"}]
           timings)
        "run order, ms to 0.1; skipped and untimed vars are left out")
    (is (= ["demo.core-test/slow" "demo.core-test/boom"]
           (mapv :test (runner/slowest timings 2))))
    (is (= 4 (count (runner/slowest timings runner/slowest-default))) "fewer vars than N: all of them")
    (is (= [] (runner/slowest timings 0)))))

;; ---------------------------------------------------------------- ks-wzy perf mode

;; INTENT-TEST: LOOP-PERF-MODE-008
(deftest perf-vars-are-the-perf-tagged-test-vars-of-the-targets
  (require 'kaocha-sublime.runner-fixture :reload)
  (is (= '[kaocha-sublime.runner-fixture/timed]
         (runner/perf-vars '[kaocha-sublime.runner-fixture])) "a namespace: its ^:perf deftests only")
  (is (= '[kaocha-sublime.runner-fixture/timed]
         (runner/perf-vars '[kaocha-sublime.runner-fixture/timed])) "a ^:perf var target")
  (is (= [] (runner/perf-vars '[kaocha-sublime.runner-fixture/present])) "an untagged var target")
  (is (= [] (runner/perf-vars '[kaocha-sublime.runner-fixture/not-a-test])) "a plain def"))

;; INTENT-TEST: LOOP-PERF-MODE-008
(deftest a-perf-run-unskips-perf-at-the-top-level-and-in-every-suite
  (let [probe-unskip (requiring-resolve 'kaocha-sublime.probe/unskip-meta)
        cfg {:kaocha.filter/skip-meta [:perf :slow]
             :kaocha/tests [{:kaocha.testable/id :unit :kaocha.filter/skip-meta [:perf]}
                            {:kaocha.testable/id :perf :kaocha.filter/focus-meta [:perf]}]}]
    (is (= {:kaocha.filter/skip-meta [:slow]
            :kaocha/tests [{:kaocha.testable/id :unit :kaocha.filter/skip-meta []}
                           {:kaocha.testable/id :perf :kaocha.filter/focus-meta [:perf]}]}
           (probe-unskip cfg [:perf])))
    (is (= cfg (probe-unskip cfg nil)) "an ordinary check keeps tests.edn's skips")))

;; INTENT-TEST: LOOP-PERF-MODE-008
(deftest with-no-namespace-named-perf-mode-takes-the-default-suites-test-namespaces
  (let [test-namespaces @#'runner/test-namespaces
        filemap {(io/file "test/kaocha_sublime/runner_test.clj") 'kaocha-sublime.runner-test
                 (io/file "test/kaocha_sublime/driver.clj") 'kaocha-sublime.driver
                 (io/file "src/kaocha_sublime/runner.clj") 'kaocha-sublime.runner}]
    (is (= '[kaocha-sublime.runner-test]
           (binding [*out* (java.io.StringWriter.) *err* (java.io.StringWriter.)] (test-namespaces filemap))))))

;; INTENT-TEST: LOOP-PERF-MODE-008
(deftest a-perf-check-without-perf-tests-is-refused-by-name
  ;; The refusal comes after a complete reload and runs nothing: no nested Kaocha run.
  (let [r (runner/check! ["kaocha-sublime.runner-fixture/present"] {:perf true})]
    (is (= "fail" (:status r)))
    (is (= "focus" (:stage r)))
    (is (= "no ^:perf test vars in: kaocha-sublime.runner-fixture/present" (:error r)))
    (is (= [] (:perf-selected r)))
    (is (= ["kaocha-sublime.runner-fixture"] (:reload-targets r)))))

;; ---------------------------------------------------------------- ks-mn0 repeat

;; INTENT-TEST: LOOP-REPEAT-007
(deftest a-repeat-run-can-skip-the-reload
  (let [r (runner/check! ["kaocha-sublime.runner-fixture/absent"] {:reload false})]
    (is (= "focus" (:stage r)))
    (is (false? (:reloaded r)))
    (is (= [] (:reload-targets r)) "nothing reloaded"))
  (let [r (runner/check! ["kaocha-sublime.runner-fixture/absent"])]
    (is (not (contains? r :reloaded)) "the default reloads, as before")
    (is (= ["kaocha-sublime.runner-fixture"] (:reload-targets r)))))

;; ---------------------------------------------------------------- reload unmaps deleted definitions

(def ^:private unmap-header
  "(ns kaocha-sublime.unmap-fixture (:require [clojure.test :refer [deftest is]]))\n(defonce state (atom 0))\n(defprotocol Shape (area [s]))\n(defrecord Sq [n] Shape (area [_] (* n n)))\n")

;; INTENT-TEST: LOOP-RELOAD-UNMAP-013
(deftest a-definition-deleted-from-its-file-is-unmapped-and-defonce-state-survives
  ;; Transient file under test/ (deleted in finally); the absent-var target stops each check
  ;; at the focus refusal after a complete reload, so no nested Kaocha run.
  (let [f (io/file "test/kaocha_sublime/unmap_fixture.clj")
        target ["kaocha-sublime.unmap-fixture/absent"]
        fixture #(ns-resolve 'kaocha-sublime.unmap-fixture %)]
    (try
      (spit f (str unmap-header "(defn gone [] :old)\n(defn kept [] :kept)\n(deftest deleted-test (is true))\n(defn start! [] (def client :connected))\n"))
      (is (= "focus" (:stage (runner/check! target))))
      (is (= :old ((fixture 'gone))))
      ((fixture 'start!))
      (swap! @(fixture 'state) inc)
      (let [state-atom @(fixture 'state)
            state-var (fixture 'state)
            shape-var (fixture 'Shape)
            kept-var (fixture 'kept)]
        (spit f (str unmap-header "(defn kept [] :kept-2)\n(defn start! [] (def client :connected))\n"))
        (let [r (runner/check! target)]
          (is (= "focus" (:stage r)) "the reload succeeded")
          (is (some #(and (= "client" (:var %)) (= "still-in-file" (:reason %))) (:kept r))
              "the kept reason reaches the public receipt")
          (is (not-any? #(= "client" (:var %)) (get-in r [:stale :defs]))
              "a retained definition is not a stale-definition warning")
          (is (nil? (fixture 'gone)) "the deleted function's var is gone")
          (is (thrown? Exception (eval '(kaocha-sublime.unmap-fixture/gone)))
              "calling it fails, as in a cold JVM")
          (is (nil? (fixture 'deleted-test)) "a deleted test var is gone too")
          (is (= [{:ns "kaocha-sublime.unmap-fixture" :var "deleted-test"
                   :at "test/kaocha_sublime/unmap_fixture.clj:7"}
                  {:ns "kaocha-sublime.unmap-fixture" :var "gone"
                   :at "test/kaocha_sublime/unmap_fixture.clj:5"}]
                 (sort-by :var (:unmapped r)))
              "each unmapped var with where the file used to define it")
          (is (identical? state-var (fixture 'state)) "never remove-ns: the defonce var is the same object")
          (is (identical? state-atom @(fixture 'state)) "and keeps its state")
          (is (= 1 @@(fixture 'state)))
          (is (identical? shape-var (fixture 'Shape)) "the protocol var keeps its identity")
          (is (identical? kept-var (fixture 'kept)) "a redefined var is the same Var")
          (is (= :kept-2 ((fixture 'kept))) "with the new body")
          (is (= 9 ((fixture 'area) ((fixture '->Sq) 3))) "the record still satisfies the protocol"))
        (let [r (runner/check! target)]
          (is (not (contains? r :unmapped)) "nothing more to unmap on the next check")))
      (finally
        (.delete f)
        (remove-ns 'kaocha-sublime.unmap-fixture)))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-013
(deftest only-vars-the-file-defined-are-unmapped
  (let [reload-ns (create-ns 'kaocha-sublime.unmap-unit)
        source (.getCanonicalFile (java.io.File/createTempFile "unmap-unit-" ".clj"))]
    (try
      (spit source "")
      ;; What `def` leaves: a var whose :file is the resource path of the file that defined it.
      (reset-meta! (intern reload-ns 'from-file 1) {:file (.getPath source) :line 3})
      (reset-meta! (intern reload-ns 'from-other 2) {:file "kaocha_sublime/other_part.clj" :line 9})
      (intern reload-ns 'runtime 3)
      (let [before (reload/interned-meta 'kaocha-sublime.unmap-unit)]
        (is (= #{'from-file 'from-other 'runtime} (set (keys before))))
        ;; A "reload" that redefines nothing:
        (let [r (reload/unmap-stale! 'kaocha-sublime.unmap-unit before source)]
          (is (= '[from-file] (mapv :var (:unmapped r))) "the file's own definition is unmapped")
          (is (= '[from-other] (mapv :var (:kept r))) "a var another file defined is kept and listed")
          (is (= 1 (:dynamic r)) "a runtime intern without :file is counted, never unmapped")
          (is (nil? (ns-resolve reload-ns 'from-file)))
          (is (some? (ns-resolve reload-ns 'from-other)))
          (is (some? (ns-resolve reload-ns 'runtime)))))
      (is (nil? (reload/interned-meta 'kaocha-sublime.no-such-namespace)))
      (finally (.delete source) (remove-ns 'kaocha-sublime.unmap-unit)))))

(defn- with-source [text f]
  (let [source (.getCanonicalFile (java.io.File/createTempFile "reload-014-" ".clj"))
        ns-sym (gensym "reload-014-")
        ns (create-ns ns-sym)]
    (try
      (binding [*ns* ns]
        (clojure.core/refer 'clojure.core)
        (spit source text)
        (load-file (.getPath source))
        (f ns-sym source))
      (finally (.delete source) (remove-ns ns-sym)))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-def-inside-a-function-body-survives-a-reload
  (with-source "(defn start! [] (def ^:private client :connected))\n(defonce state (atom 1))"
    (fn [ns-sym source]
      ;; Compilation interns client even though start! has never run.
      (let [client (ns-resolve ns-sym 'client)
            state @(ns-resolve ns-sym 'state)
            before (reload/interned-meta ns-sym)]
        (load-file (.getPath source))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (identical? client (ns-resolve ns-sym 'client)))
          (is (empty? (:unmapped r)))
          (is (identical? state @(ns-resolve ns-sym 'state))))
        ((ns-resolve ns-sym 'start!))
        (let [before (reload/interned-meta ns-sym)]
          (load-file (.getPath source))
          (let [r (reload/unmap-stale! ns-sym before source)]
            (is (some #(and (= 'client (:var %)) (= :still-in-file (:reason %))) (:kept r))))
          (is (= :connected @(ns-resolve ns-sym 'client))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-deleted-definition-is-still-unmapped
  (with-source "(defn gone [] :old)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)]
        (spit source "")
        (is (= '[gone] (mapv :var (:unmapped (reload/unmap-stale! ns-sym before source)))))
        (is (nil? (ns-resolve ns-sym 'gone)))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-mentioned-but-undefined-symbol-is-still-unmapped
  (with-source "(def gone 1)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)]
        (spit source "(comment gone)\n'(gone)\n::keyword")
        (is (= '[gone] (mapv :var (:unmapped (reload/unmap-stale! ns-sym before source)))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-definition-moved-into-a-comment-or-quoted-data-is-unmapped
  ;; The stale-pass this rule exists to refuse: commenting a test out leaves the old
  ;; test executable in the warm image, where a cold JVM has no such test at all.
  (with-source "(clojure.test/deftest deleted-test (clojure.test/is true))
(def gone 1)
(defn also-gone [] :old)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)]
        (is (= '[also-gone deleted-test gone] (sort (keys (select-keys before '[deleted-test gone also-gone]))))
            "all three were loaded")
        (spit source (str "(comment (clojure.test/deftest deleted-test (clojure.test/is true)))\n"
                          "'(def gone 1)\n"
                          "(clojure.core/comment (defn also-gone [] :old))\n"
                          "(def still-here 1)"))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (= '[also-gone deleted-test gone] (sort (mapv :var (:unmapped r))))
              "a comment form and quoted data define nothing, at any depth")
          (is (empty? (:kept r)))
          (is (every? #(nil? (ns-resolve ns-sym %)) '[deleted-test gone also-gone])))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-form-that-looks-like-the-readers-eof-sentinel-does-not-end-the-scan
  ;; ::eof read in kaocha-sublime.reload is the keyword below, an ordinary form any
  ;; file may contain; as a sentinel it would stop the scan at line 1 and report every
  ;; definition after it as deleted.
  (with-source "(defn start! [] (def client :connected))"
    (fn [ns-sym source]
      ((ns-resolve ns-sym 'start!))      ; so the inner def's var carries this file's :file
      (let [before (reload/interned-meta ns-sym)]
        (spit source ":kaocha-sublime.reload/eof\n(defn start! [] (def client :connected))\n")
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (empty? (:unmapped r)) "the scan reads past it and sees the whole file")
          (is (= '[client start!] (sort (mapv :var (:kept r)))))
          (is (every? #(= :still-in-file (:reason %)) (:kept r))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest only-clojure-cores-comment-is-a-comment-form
  (with-source "(defn start! [] (def client :connected))\n(def gone 1)"
    (fn [ns-sym source]
      ((ns-resolve ns-sym 'start!))      ; so the inner def's var carries this file's :file
      (let [before (reload/interned-meta ns-sym)]
        (spit source (str "(helper/comment (defn start! [] (def client :connected)))\n"
                          "(clojure.core/comment (def gone 1))\n"))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (= '[gone] (mapv :var (:unmapped r)))
              "clojure.core/comment is the comment form, by its own name")
          (is (= '[client start!] (sort (mapv :var (:kept r))))
              "helper/comment is an ordinary function that evaluates its arguments")
          (is (every? #(= :still-in-file (:reason %)) (:kept r))))
        ;; An ns form that aliases clojure.core: through that alias it IS the comment form.
        (spit source (str "(ns " ns-sym " (:require [clojure.core :as core]))\n"
                          "(core/comment (defn start! [] (def client :connected)))\n"))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (= '[client start!] (sort (mapv :var (:unmapped r))))
              "an alias the file gives clojure.core resolves to it"))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-redefined-comment-is-still-read-as-the-comment-form
  ;; The documented limit (Gene, 2026-11-15, after review rounds 4-7 on shadowing): every
  ;; call headed by comment is the comment form. A file that redefines comment loses the
  ;; definitions its calls would make, loudly on the next reload that needs them; a
  ;; commented-out definition is never kept, whatever else the file defines.
  (with-source "(defn start! [] (def client :connected))\n(def gone 1)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)]
        (spit source (str "(ns " ns-sym " (:refer-clojure :exclude [comment]))\n"
                          "(comment (defn comment [x] x))\n"
                          "(do (defn comment [& xs] xs) (comment (defn start! [] (def client :connected))))\n"
                          "(comment (def gone 1))\n"))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (= '[gone start!] (sort (mapv :var (:unmapped r))))
              "definitions inside comment calls are not definitions, redefined comment or not")
          (is (not-any? #(= 'start! (:var %)) (:kept r))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest an-unreadable-file-unmaps-nothing
  (with-source "(def one 1) (def two 2)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)
            err (java.io.StringWriter.)]
        (spit source "(def broken")
        (let [r (binding [*err* err] (reload/unmap-stale! ns-sym before source))]
          (is (empty? (:unmapped r)))
          (is (every? #(ns-resolve ns-sym %) '[one two]))
          (is (= [:unreadable-file :unreadable-file] (mapv :reason (:kept r))))
          (is (= [(str "reload: cannot read source forms for " ns-sym "; unmapping nothing")]
                 (str/split-lines (str err)))
              "one warning for the namespace, saying what it could not do"))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-file-that-fails-to-read-with-an-error-unmaps-nothing
  ;; A form nested past the stack (measured: 100k nested lists) throws
  ;; StackOverflowError, not an Exception, and an Error while reading is as little
  ;; evidence of a deletion as a reader exception is. The Error is injected rather than
  ;; provoked: really overflowing the stack of a warm JVM other repos share, on every
  ;; suite run, costs more than this line of coverage is worth.
  (with-source "(def one 1)"
    (fn [ns-sym source]
      (let [before (reload/interned-meta ns-sym)
            err (java.io.StringWriter.)
            reader io/reader]
        (let [r (binding [*err* err]
                  (with-redefs [io/reader (fn [& args]
                                            (if (= (seq args) [source])
                                              (throw (StackOverflowError.))
                                              (apply reader args)))]
                    (reload/unmap-stale! ns-sym before source)))]
          (is (empty? (:unmapped r)))
          (is (= [:unreadable-file] (mapv :reason (:kept r))))
          (is (some? (ns-resolve ns-sym 'one)))
          (is (= [(str "reload: cannot read source forms for " ns-sym "; unmapping nothing")]
                 (str/split-lines (str err)))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest source-definitions-are-read-once-and-only-for-candidates
  (with-source ""
    (fn [ns-sym source]
      (let [names '[a b c d e f g h i j k l]
            reader io/reader
            reads (atom 0)]
        (doseq [sym names]
          (reset-meta! (intern (find-ns ns-sym) sym 1) {:file (.getPath source)}))
        (spit source "[{:nested (fn [] (def ^String a nil))}]\n(defonce b nil)\n(defn c [])\n(defn- d [])\n(defmacro e [])\n(defmulti f identity)\n(declare g h)\n#?(:clj (deftest i))\n(defprotocol j)\n(defrecord k [])\n(deftype l [])\n::qualified")
        (with-redefs [io/reader (fn [& args] (swap! reads inc) (apply reader args))]
          (reload/unmap-stale! ns-sym {} source)
          (is (zero? @reads) "no source read without candidates")
          (let [r (reload/unmap-stale! ns-sym (reload/interned-meta ns-sym) source)]
            (is (= 1 @reads) "one read shared by all candidates")
            (is (empty? (:unmapped r)))
            (is (= (set names) (set (map :var (:kept r)))))
            (is (every? #(= :still-in-file (:reason %)) (:kept r)))))
        (spit source "#=(throw (Exception. \"must never evaluate\"))")
        (let [err (java.io.StringWriter.)
              r (binding [*err* err]
                  (reload/unmap-stale! ns-sym (reload/interned-meta ns-sym) source))]
          (is (empty? (:unmapped r)) "read-eval is disabled")
          (is (= [(str "reload: cannot read source forms for " ns-sym "; unmapping nothing")]
                 (str/split-lines (str err)))
              "the refused read is the one warning on stderr"))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest macro-made-vars-survive-a-reload
  (with-source "(defrecord Foo [x])
(deftype Bar [x])
(defprotocol Ping (ping [this]))
(defmacro def-state [n] `(def ~n (atom 1)))
(def-state state)
(defmacro def-something [n] `(defn ~n [] :project))
(def-something project-made)"
    (fn [ns-sym source]
      (let [names '[->Foo map->Foo ->Bar Ping ping state project-made]
            vars (mapv #(ns-resolve ns-sym %) names)
            before (reload/interned-meta ns-sym)]
        (load-file (.getPath source))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (empty? (:unmapped r)))
          ;; Why they survive, stated so this test can fail: a top-level defrecord,
          ;; deftype, defprotocol or def-making macro is re-evaluated by the load, which
          ;; gives every var it makes a fresh metadata map. None of them is a candidate,
          ;; so the file's text (which names Foo and Bar, never ->Foo or map->Foo) is
          ;; never asked about them. The candidate cases are the test below.
          (doseq [sym names]
            (is (not (identical? (get before sym) (meta (ns-resolve ns-sym sym))))
                (str sym " was redefined by the load")))
          (is (empty? (:kept r)))
          (is (zero? (:dynamic r)))
          (doseq [[sym v] (map vector names vars)]
            (is (some? v) (str sym))
            (is (identical? v (ns-resolve ns-sym sym)) (str sym)))
          (is (= {:x 7} (into {} ((ns-resolve ns-sym '->Foo) 7))))
          (is (= {:x 8} (into {} ((ns-resolve ns-sym 'map->Foo) {:x 8}))))
          (is (some? ((ns-resolve ns-sym '->Bar) 9)))
          (is (= 1 @@(ns-resolve ns-sym 'state)))
          (is (= :project ((ns-resolve ns-sym 'project-made)))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-macro-made-definition-the-reload-does-not-redefine-is-kept
  ;; The field case, through a macro: the def is inside a body that ran once (so the var
  ;; carries this file's :file) and the reload does not run it again, so nothing but the
  ;; file's own text can say the var is still defined.
  (with-source "(defmacro def-lazy [n] `(defn ~(symbol (str \"start-\" n)) [] (def ~n :lazy)))
(def-lazy lazily)
(defn init [] (defrecord Foo [x]) (deftype Bar [y]) (defprotocol Ping (ping [this])))"
    (fn [ns-sym source]
      ((ns-resolve ns-sym 'start-lazily))
      ((ns-resolve ns-sym 'init))
      (let [before (reload/interned-meta ns-sym)
            candidate? (fn [sym] (identical? (get before sym) (meta (ns-resolve ns-sym sym))))]
        (load-file (.getPath source))
        (let [r (reload/unmap-stale! ns-sym before source)
              kept (into {} (map (juxt :var :reason)) (:kept r))]
          (is (empty? (:unmapped r)))
          (is (candidate? 'lazily) "the macro's def ran once; the reload does not run it again")
          (is (= :still-in-file (kept 'lazily))
              "and the macro call in the file still names it")
          (is (= :lazy @(ns-resolve ns-sym 'lazily)))
          (is (candidate? 'Ping) "defprotocol inside a body the reload does not run")
          (is (= :still-in-file (kept 'Ping)) "the file still has the defprotocol form")
          (is (= 1 (:dynamic r)) "the protocol method var has no :file: kept, never unmapped")
          (is (some? (ns-resolve ns-sym 'ping)))
          (doseq [sym '[->Foo map->Foo ->Bar start-lazily]]
            (is (not (candidate? sym))
                (str sym " is redefined by the load, so the file's text is never consulted for it"))
            (is (some? (ns-resolve ns-sym sym)) (str sym)))
          (is (= {:x 7} (into {} ((ns-resolve ns-sym '->Foo) 7))))
          (is (some? ((ns-resolve ns-sym '->Bar) 9))))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest an-interned-var-survives-a-reload
  (with-source "(defn start! [] (intern *ns* 'runtime-value :connected))"
    (fn [ns-sym source]
      ((ns-resolve ns-sym 'start!))
      (let [v (ns-resolve ns-sym 'runtime-value)
            before (reload/interned-meta ns-sym)]
        (is (nil? (:file (meta v))))
        (load-file (.getPath source))
        (let [r (reload/unmap-stale! ns-sym before source)]
          (is (= 1 (:dynamic r)))
          (is (identical? v (ns-resolve ns-sym 'runtime-value)))
          (is (= :connected @v)))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest the-first-reload-after-start-unmaps-a-deleted-definition
  (with-source "(defn gone [] :old)"
    (fn [ns-sym source]
      (spit source "")
      ;; No prior reload/unmap call or previous-source cache exists.
      (let [before (reload/interned-meta ns-sym)]
        (load-file (.getPath source))
        (is (= '[gone] (mapv :var (:unmapped (reload/unmap-stale! ns-sym before source)))))
        (is (nil? (ns-resolve ns-sym 'gone)))))))

;; INTENT-TEST: LOOP-RELOAD-UNMAP-018
(deftest a-commented-out-test-is-not-run-or-counted-by-a-warm-check
  ;; The whole path a warm check takes, not the unmap function alone: a transient test
  ;; namespace under test/ (deleted in finally, so no suite run ever discovers it) is
  ;; checked twice through runner/check!, with a real nested Kaocha run each time. The
  ;; nested run gets its own report counters, as a probe's run does, so the enclosing
  ;; suite's counts are untouched.
  (let [f (io/file "test/kaocha_sublime/comment_probe_test.clj")
        ns-sym 'kaocha-sublime.comment-probe-test
        header (str "(ns " ns-sym " (:require [clojure.test :refer [deftest is]]))\n"
                    "(deftest anchor (is true))\n")
        check! (fn []
                 (let [answer (atom nil)]
                   (with-out-str
                     (binding [clojure.test/*test-out* *out* clojure.test/*report-counters* nil]
                       (reset! answer (runner/check! [(str ns-sym)]))))
                   @answer))]
    (try
      (spit f (str header "(deftest commented-out (is true))\n"))
      (let [r (check!)]
        (is (= "pass" (:status r)) (:error r))
        (is (= 2 (get-in r [:counts :tests])) "both tests ran"))
      (spit f (str header "(comment (deftest commented-out (is true)))\n"))
      (let [r (check!)]
        (is (= "pass" (:status r)) (:error r))
        (is (= 1 (get-in r [:counts :tests]))
            "the commented-out test is neither executed nor counted, as in a cold JVM")
        (is (some #(= "commented-out" (:var %)) (:unmapped r))
            "and the receipt says the reload unmapped it")
        (is (nil? (ns-resolve ns-sym 'commented-out))))
      ;; Review round 5 (codex): a bare comment inside a top-level do is still the comment
      ;; form, so the test it wraps is gone in a cold JVM and must be gone warm too.
      (spit f (str header "(deftest commented-out (is true))\n"))
      (is (= 2 (get-in (check!) [:counts :tests])) "the test is back")
      (spit f (str header "(do (comment (deftest commented-out (is true))))\n"))
      (let [r (check!)]
        (is (= "pass" (:status r)) (:error r))
        (is (= 1 (get-in r [:counts :tests]))
            "a test commented out inside a top-level do is not counted either")
        (is (nil? (ns-resolve ns-sym 'commented-out))))
      (finally
        (.delete f)
        (remove-ns ns-sym)))))


;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
(deftest lifetime-verdict-table
  (let [state {:now 2000 :last-activity 1000 :busy? false :root-exists? true :ttl-ms 1000}]
    (doseq [[changes verdict] [[{:now 1999} nil]
                               [{} :idle-ttl]
                               [{:now 2001} :idle-ttl]
                               [{:busy? true} nil]
                               [{:root-exists? false} :root-gone]
                               [{:root-exists? false :busy? true} nil]
                               [{:ttl-ms 0} nil]
                               [{:ttl-ms 0 :root-exists? false} :root-gone]]]
      (is (= verdict (runner/lifetime-verdict (merge state changes))) (pr-str changes)))
    (doseq [[previous-missing? verdict] [[false :idle-ttl] [true :root-gone]]]
      (let [activity (atom {:last-activity (:last-activity state)
                            :root-missing? previous-missing?})]
        (is (= verdict (runner/watchdog-tick! activity (constantly (:now state))
                                              (constantly false) (:ttl-ms state) :reason))
            (if previous-missing? "second missing sample" "first missing sample"))))))

;; INTENT-TEST: LOOP-SESSION-OWNERSHIP-025
(deftest session-ownership-reads-top-level-fields-in-any-order
  (let [session (java.io.File/createTempFile "runner-session" ".json")
        fields {:root "\"root\": \"/project/\\\"quoted\\\"\""
                :pid "\"pid\": 123"
                :generation "\"generation\": \"ours\""}]
    (try
      (doseq [order [[:root :pid :generation] [:root :generation :pid]
                     [:pid :root :generation] [:pid :generation :root]
                     [:generation :root :pid] [:generation :pid :root]]]
        (let [[a b c] (map fields order)]
          (spit session (str " \n{\t\"port\": 5555,\n" a ",\n"
                             "\"owner\": {\"generation\": \"theirs\", \"labels\": [true, null]},\n"
                             b ",\n" c ",\n\"role\": \"test-only\"}\r\n"))
          (is (#'runner/own-session? session "ours") (pr-str order))
          (is (not (#'runner/own-session? session "theirs")) (pr-str order))))
      (spit session "{\"r\\u006fot\":\"/project\",\"pid\":123,\"\\u0067eneration\":\"ours\\\\\\/\\u263a\"}")
      (is (#'runner/own-session? session "ours\\/☺") "JSON escapes in keys and generation")
      (let [prefix "{\"root\":\"/project\",\"pid\":123,\"generation\":\"ours\",\"extra\":"
            open (apply str (repeat 12000 "["))
            close (apply str (repeat 12000 "]"))]
        (spit session (str prefix open "null" close "}"))
        (is (#'runner/own-session? session "ours") "deep additional value")
        (spit session (str prefix open "null" close ",}"))
        (is (not (#'runner/own-session? session "ours")) "deep malformed object"))
      (doseq [invalid ["{\"root\":\"/project\",\"pid\":123,\"generation\":\"ours\","
                       "{\"root\":\"/project\",\"pid\":123,\"generation\":\"ours\"} junk"
                       "{\"root\":\"/project\",\"pid\":123,\"generation\":\"ours\",\"owner\":[1,]}"
                       "{\"root\":\"/project\",\"pid\":123,\"generation\":\"ours\",\"generation\":\"theirs\"}"
                       "{\"root\":null,\"pid\":123,\"generation\":\"ours\"}"
                       "{\"root\":\"/project\",\"pid\":123,\"generation\":7}"
                       "{\"root\":\"/project\",\"pid\":\"123\",\"generation\":\"ours\"}"
                       "{\"root\":\"/project\",\"pid\":123,\"owner\":{\"generation\":\"ours\"}}"]]
        (spit session invalid)
        (is (not (#'runner/own-session? session "ours")) invalid))
      (finally (.delete session)))))

;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
(deftest check-activity-logs-a-failed-touch
  (let [activity (atom {:session (io/file "session.json") :last-activity -1})
        original System/err
        captured (java.io.ByteArrayOutputStream.)]
    (with-open [errors (java.io.PrintStream. captured)]
      (try
        (System/setErr errors)
        (with-redefs-fn {#'runner/lifetime activity
                         #'runner/monotonic-ms (constantly 1000)
                         #'runner/own-session? (fn [& _] (throw (java.io.IOException. "touch failed")))}
          #(is (= :checked (#'runner/with-check-activity (constantly :checked)))))
        (is (= 1000 (:last-activity @activity)))
        (is (= (repeat 2 "DEV_LOOP_ACTIVITY could not update state: touch failed")
               (filter #(str/starts-with? % "DEV_LOOP_ACTIVITY ")
                       (str/split-lines (str captured)))))
        (finally (System/setErr original))))))

;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
(deftest watchdog-keeps-sampling-after-a-lock-error
  (let [root (.toFile (java.nio.file.Files/createTempDirectory
                       "runner-watchdog" (make-array java.nio.file.attribute.FileAttribute 0)))
        dir (io/file root ".dev-loop")
        step! @#'runner/watchdog-step!
        samples (java.util.concurrent.Semaphore. 2)
        first-sample? (atom true)
        recovered (promise)]
    (.mkdir dir)
    (try
      (with-open [replacement (java.io.RandomAccessFile. (io/file dir "lock") "rw")]
        (with-redefs-fn
          {#'runner/identity-data {:root (str root) :generation "ours"}
           #'runner/lifetime (atom nil)
           #'runner/wait-for-watchdog-sample! #(.acquire samples)
           #'runner/watchdog-step!
           (fn [dir generation activity _ root-exists? _ channel _]
             (let [;; A closed FileChannel throws from the real tryLock call.
                   channel (if (compare-and-set! first-sample? true false)
                             (doto ^java.nio.channels.FileChannel channel .close)
                             (.getChannel replacement))]
               (reset! activity {:last-activity 0})
               (step! dir generation activity (constantly 1000)
                      root-exists? 1000 channel #(deliver recovered true))))}
          (fn []
            (let [watchdog (#'runner/start-watchdog! nil)]
              (try
                (is (.isFile (io/file dir "check.lock")))
                (is (= true (deref recovered 5000 :timeout)))
                (finally
                  (.setUncaughtExceptionHandler watchdog
                                               (reify Thread$UncaughtExceptionHandler
                                                 (uncaughtException [_ _ e]
                                                   (when-not (instance? InterruptedException e)
                                                     (.printStackTrace e)))))
                  (.interrupt watchdog)
                  (.join watchdog 1000)))))))
      (finally
        (doseq [file (reverse (file-seq root))]
          (.delete file))))))

;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
;; INTENT-TEST: LOOP-IDLE-RESET-033
(deftest watchdog-waits-for-the-check
  (let [ttl 900000
        clock (atom 0)
        activity (atom {:session (io/file "session.json") :last-activity 0})
        thread (promise)
        sampled (promise)
        exits (atom [])
        tick #(runner/watchdog-tick! activity (fn [] (deliver sampled true) @clock)
                                     (constantly true) ttl (fn [exit] (swap! exits conj exit)))]
    (with-redefs-fn {#'runner/lifetime activity
                     #'runner/monotonic-ms (fn [] @clock)
                     #'runner/own-session? (constantly false)}
      (fn []
        (let [watchdog (#'runner/with-check-activity
                        (fn []
                          (reset! clock (+ ttl 60000))
                          (let [task (future (deliver thread (Thread/currentThread)) (tick))
                                worker (deref thread 1000 nil)
                                deadline (+ (System/nanoTime) 1000000000)]
                            (when worker
                              (while (and (not (realized? sampled))
                                          (not= Thread$State/BLOCKED (.getState worker))
                                          (< (System/nanoTime) deadline))
                                (Thread/yield)))
                            (is (false? (realized? sampled)) "watchdog cannot sample an in-flight check")
                            (is (= Thread$State/BLOCKED (some-> worker .getState)))
                            task)))]
          (is (nil? (deref watchdog 1000 ::blocked)))
          (is (empty? @exits))
          (swap! clock + ttl)
          (tick)
          (is (= [{:reason :idle-ttl :idle_s 900.0}] @exits)))))))

;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
(deftest watchdog-requires-consecutive-missing-root-samples
  (let [activity (atom {:last-activity 0})
        present? (atom false)
        exits (atom [])
        tick #(runner/watchdog-tick! activity (constantly 1000) (fn [] @present?) 0
                                     (fn [exit] (swap! exits conj (:reason exit))))]
    (tick)
    (reset! present? true)
    (tick)
    (reset! present? false)
    (tick)
    (is (empty? @exits))
    (tick)
    (is (= [:root-gone] @exits))))

;; INTENT-TEST: LOOP-RUNNER-LIFETIME-023
(deftest watchdog-publishes-with-the-cli-lock
  (let [dir (.toFile (java.nio.file.Files/createTempDirectory
                     "runner-lifetime" (make-array java.nio.file.attribute.FileAttribute 0)))
        lock-file (io/file dir "lock")
        session (io/file dir "session.json")
        retired (io/file dir "session.exited.json")
        exit (io/file dir "exit.json")
        activity (atom {:last-activity 0})
        exits (atom 0)
        child (.start (ProcessBuilder.
                       ["python3" "-c"
                        (str "import fcntl, sys\n"
                             "with open(sys.argv[1], 'a') as lock:\n"
                             "    fcntl.lockf(lock, fcntl.LOCK_EX)\n"
                             "    print('locked', flush=True)\n"
                             "    sys.stdin.read()\n")
                        (str lock-file)]))
        session-text #(runner/write-json (array-map :root (str dir) :pid 123
                                                    :generation % :role "test-only"))]
    (try
      (with-open [file (java.io.RandomAccessFile. lock-file "rw")
                  output (io/reader (.getInputStream child))]
        (let [tick #(#'runner/watchdog-step! dir % activity (constantly 1000)
                                               (constantly true) 1000 (.getChannel file)
                                               (fn [] (swap! exits inc)))]
          (spit session (session-text "ours"))
          (is (= "locked" (.readLine output)))
          (tick "ours")
          (is (zero? @exits))
          (is (not (.exists exit)))
          (is (.exists session))
          (.close (.getOutputStream child))
          (is (= 0 (.waitFor child)))
          (tick "superseded")
          (is (= 1 @exits))
          (is (= (session-text "ours") (slurp session)))
          (is (not (.exists exit)))
          (swap! activity dissoc :exiting?)
          (tick "ours")
          (is (= 2 @exits))
          (is (not (.exists session)))
          (is (= (session-text "ours") (slurp retired)))
          (let [receipt (slurp exit)
                at (second (re-find #"\"at\":\"([^\"]+)\"" receipt))]
            (is (str/includes? receipt "\"reason\":\"idle-ttl\""))
            (is (str/includes? receipt "\"idle_s\":1.0"))
            (is (str/includes? receipt "\"generation\":\"ours\""))
            (is (instance? java.time.Instant (java.time.Instant/parse at))))))
      (finally
        (.destroyForcibly child)
        (doseq [f (reverse (file-seq dir))]
          (.delete f))))))

;; INTENT-TEST: LOOP-RECYCLE-METASPACE-048
(deftest metaspace-recycle-threshold
  (let [threshold (* 300 1024 1024)]
    (is (false? (runner/recycle-metaspace? nil 300)))
    (is (false? (runner/recycle-metaspace? threshold 0)))
    (is (false? (runner/recycle-metaspace? (dec threshold) 300)))
    (is (true? (runner/recycle-metaspace? threshold 300)))
    (is (true? (runner/recycle-metaspace? (inc threshold) 300)))
    (is (false? (runner/recycle-metaspace? Long/MAX_VALUE Long/MAX_VALUE)))))

;; INTENT-TEST: LOOP-RECYCLE-REPLY-049
(deftest metaspace-recycle-without-pool
  (let [activity (atom {:recycle-metaspace-mib 300 :check-count 0})
        reply {:status "pass" :counts {:assertions 1}}
        samples (atom 0)]
    (with-redefs-fn {#'runner/lifetime activity
                     #'runner/run-check! (constantly reply)
                     #'runner/used-metaspace-bytes #(do (swap! samples inc) nil)}
      (fn []
        (is (= reply (runner/check! ["a-test"])))
        (is (= 1 @samples))
        (is (= 1 (:check-count @activity)))
        (is (nil? (#'runner/recycle-after-check! #(throw (AssertionError. "unexpected shutdown")))))))))

;; INTENT-TEST: LOOP-RECYCLE-METASPACE-048
(deftest metaspace-retirement-publishes-exit
  (let [dir (.toFile (java.nio.file.Files/createTempDirectory
                     "runner-recycle" (make-array java.nio.file.attribute.FileAttribute 0)))
        session (io/file dir "session.json")
        exit (io/file dir "exit.json")
        activity (atom {:session session :recycle-metaspace-mib 300 :check-count 139})
        shutdowns (atom 0)]
    (spit session (runner/write-json {:root (str dir) :pid 123 :generation "ours"}))
    (try
      (with-redefs-fn {#'runner/lifetime activity
                       #'runner/identity-data {:generation "ours"}
                       #'runner/run-check! (constantly {:status "pass"})
                       #'runner/used-metaspace-bytes (constantly (* 312 1024 1024))}
        (fn []
          (is (= {:status "pass" :recycle_due true :metaspace_mib 312}
                 (runner/check! ["a-test"])))
          (is (= {:status "pass" :recycle_due true :metaspace_mib 312}
                 (runner/check! ["a-test"] {:count-check false})))
          (is (.exists session))
          (is (zero? @shutdowns))
          (#'runner/recycle-after-check! #(swap! shutdowns inc))
          (is (= 1 @shutdowns))
          (is (not (.exists session)))
          (is (.isFile (io/file dir "session.exited.json")))
          (let [receipt (slurp exit)]
            (is (str/includes? receipt "\"reason\":\"recycle-metaspace\""))
            (is (str/includes? receipt "\"metaspace_mib\":312"))
            (is (str/includes? receipt "\"check_count\":140"))
            (is (str/includes? receipt "\"generation\":\"ours\"")))))
      (finally
        (doseq [f (reverse (file-seq dir))]
          (.delete f))))))

;; INTENT-TEST: LOOP-IDLE-RESET-033
(deftest idle-period-restarts-at-check-entry-and-exit
  (let [minute #(* % 60000)
        clock (atom 0)
        activity (atom {:session (io/file "session.json") :last-activity 0})
        tick #(runner/watchdog-tick! activity (fn [] @clock) (constantly true) (minute 15) :reason)]
    (with-redefs-fn {#'runner/lifetime activity
                     #'runner/monotonic-ms (fn [] @clock)
                     #'runner/own-session? (constantly false)
                     #'runner/check-channel (constantly nil)}
      (fn []
        (reset! clock (minute 14))
        (#'runner/with-check-activity
         (fn []
           (is (= (minute 14) (:last-activity @activity)))
           (reset! clock (minute 22))))
        (is (= (minute 22) (:last-activity @activity)))
        (reset! clock (dec (minute 37)))
        (is (nil? (tick)))
        (reset! clock (minute 37))
        (is (= :idle-ttl (tick)))
        (reset! activity {:last-activity 0})
        (reset! clock (minute 15))
        (is (= :idle-ttl (tick)))))))

;; INTENT-TEST: LOOP-IDLE-RESET-033
(deftest retirement-refuses-the-next-check
  (let [activity (atom {:last-activity 0})]
    (with-redefs-fn {#'runner/lifetime activity}
      (fn []
        (runner/watchdog-tick! activity (constantly 900000) (constantly true) 900000
                               (fn [_] (swap! activity assoc :exiting? true)))
        (is (= "lifetime" (:stage (#'runner/with-check-activity
                                   #(throw (AssertionError. "check ran after retirement"))))))))))

;; INTENT-TEST: LOOP-IDLE-RESET-033
(deftest idle-default-is-fifteen-minutes
  (let [key "dev.loop.idle-minutes"
        previous (System/clearProperty key)]
    (try
      (is (= 15 (#'runner/idle-minutes)))
      (finally (when previous (System/setProperty key previous))))))

;; INTENT-TEST: LOOP-IDLE-RESET-033
(deftest runner-check-lock-is-visible-to-inventory
  (let [file (java.io.File/createTempFile "runner-check-lock" ".lock")
        activity (atom {:check-lock file})
        try-lock #(let [child (.start (ProcessBuilder.
                                      ["python3" "-c"
                                       (str "import fcntl, sys\n"
                                            "with open(sys.argv[1]) as lock:\n"
                                            "    try: fcntl.lockf(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)\n"
                                            "    except (BlockingIOError, PermissionError): sys.exit(7)\n")
                                       (str file)]))]
                    (.waitFor child))]
    (try
      (with-redefs-fn {#'runner/lifetime activity}
        (fn []
          (is (= 7 (#'runner/with-check-activity try-lock)))
          (is (zero? (try-lock)))))
      (finally (.delete file)))))

;; INTENT-TEST: LOOP-RUN-LIMIT-034
(deftest run-limit-stops-only-overrunning-checks
  (let [clock (atom 0)
        activity (atom {:max-check-minutes 15})
        stopped (atom [])
        targets (volatile! ["sample.core-test"])
        run #(let [end %]
               (#'runner/with-run-limit targets (fn [] (reset! clock end) :passed)))]
    (with-redefs-fn {#'runner/lifetime activity
                     #'runner/monotonic-ms (fn [] @clock)
                     #'runner/stop-overrun! (fn [receipt] (swap! stopped conj receipt) receipt)}
      (fn []
        (is (= :passed (run 899999)))
        (is (empty? @stopped))
        (reset! clock 0)
        (let [receipt (run 900001)]
          (is (= ["unknown" "run-limit" "timeout" ["sample.core-test"]]
                 ((juxt :status :stage :cause :running) receipt)))
          (is (= [receipt] @stopped))
          (is (= :idle-ttl (runner/lifetime-verdict {:now 900001 :last-activity 0
                                                     :root-exists? true :ttl-ms 900000})))
          (is (= "run-limit" (:reason receipt))))
        (swap! activity assoc :max-check-minutes 0)
        (is (= :passed (run 1800001)))
        (is (= 1 (count @stopped)))))))

;; INTENT-TEST: LOOP-DYNAMIC-064
(deftest reloads-literal-target
  (let [v (requiring-resolve 'kaocha-sublime.runner-fixture/not-a-test)]
    (try
      (alter-var-root v (constantly :stale))
      ;; Exercise reload under the current check. Starting a second check!
      ;; here would try to take the same warm JVM's file lock twice.
      (let [targets ["kaocha-sublime.dynamic-fixture/missing"]
            r (#'runner/run-check! targets {} (volatile! targets))]
        (is (= "focus" (:stage r)))
        (is (= ["kaocha-sublime.runner-fixture" "kaocha-sublime.dynamic-fixture"]
               (:reload-targets r)))
        (is (= 1 @(requiring-resolve 'kaocha-sublime.dynamic-fixture/captured))))
      (finally (alter-var-root v (constantly 1))))))

;; INTENT-TEST: LOOP-THROUGH-080
(deftest dormant-runtime-cycle
  (let [deps '{root-test #{} asleep #{} bridge #{clojure.string} clojure.string #{}}
        files (zipmap (keys deps) (keys deps))
        tracker (track/add (track/tracker) deps)]
    ;; Two dormant hops and a back edge. The live helper must precede the
    ;; requested root, and the static edge must win over the runtime cycle.
    (with-redefs [dynamic/links '{root-test #{asleep} asleep #{bridge} clojure.string #{asleep}}]
      (let [[required order] (#'runner/reload-plan tracker files '[root-test] true)]
        (is (= '[clojure.string root-test] (filterv required order)))
        (is (< (.indexOf (vec order) 'clojure.string) (.indexOf (vec order) 'bridge)))))))
