(ns kaocha-sublime.defects-test
  (:refer-clojure :exclude [run!])
  (:import (java.lang ProcessHandle)
           (java.util.concurrent TimeUnit))
  (:require [clojure.java.io :as io]
            [clojure.data.json :as json]
            [clojure.java.shell :as shell]
            [clojure.test :refer [deftest is]]
            [kaocha.api :as api]
            [kaocha.classpath :as classpath]
            [kaocha.testable :as testable]
            [kaocha.plugin.run-receipt :as receipt]
            [kaocha-sublime.batch :as batch]
            [kaocha-sublime.agent-test :refer [records]]
            [kaocha-sublime.candidate :as candidate]
            [kaocha-sublime.image :as image]
            [kaocha-sublime.protocol :as protocol]
            [kaocha-sublime.probe :as probe]
            [kaocha-sublime.runner :as runner]
            [kaocha-sublime.status :as status]
            [kaocha-sublime.receipt-test :refer [temp-dir fixture-config]]))

(defn config [dir]
  (assoc (fixture-config dir) :kaocha/reporter ['kaocha.report/agent]))

(defn run! [cfg]
  (let [answer (atom nil)]
    (with-out-str
      (binding [clojure.test/*test-out* *out* clojure.test/*report-counters* nil]
        (reset! answer (try (api/run cfg) (catch Throwable t t)))))
    @answer))

(defn emergency-cleanup! [dir]
  ;; Only recover a leaked lease created by this test.
  (let [state @image/active]
    (when (and (.isHeldByCurrentThread image/run-lock)
               (= (candidate/canonical dir) (:dir state)))
      (try
        (when-let [l (get-in state [:lease :lock])] (when (.isValid l) (.release l)))
        (finally
          (try
            (when-let [c (get-in state [:lease :channel])] (.close c))
            (finally
              (compare-and-set! image/active state nil)
              (.unlock image/run-lock))))))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest failed-load-releases-lease
  (doseq [failure [:empty :throw :interrupt]]
    (let [dir (temp-dir) cfg (config dir)]
      (try
        (let [bad (case failure
                    :empty (run! (assoc cfg :kaocha.filter/focus [:mistyped.namespace]))
                    :throw (with-redefs [testable/load-testables (fn [& _] (throw (ex-info "load failed" {})))]
                             (run! cfg))
                    :interrupt (with-redefs [testable/load-testables (fn [& _] (throw (InterruptedException. "load interrupted")))]
                                 (run! cfg)))
              streams (filter #(.endsWith (.getName %) ".events") (file-seq (io/file dir)))
              events (mapcat records streams)]
          (is (instance? Throwable bad))
          (is (some #(and (= "STATUS" (first %)) (= "refused" (get-in % [1 :state]))) events))
          (is (not (.isLocked image/run-lock)))
          (is (map? (run! cfg)) "The next probe in the same image must run"))
        (finally (emergency-cleanup! (::receipt/dir cfg)))))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest dead-owner-reservation-is-reclaimed
  (let [dir (temp-dir) cfg (config dir) tmp (io/file dir "dead.edn.tmp")
        dead {:run-id "dead" :started "2000-01-01T00:00:00Z"
              :jvm-pid (.pid (ProcessHandle/current)) :process-start "2000-01-01T00:00:00Z"}]
    ;; Recycled PID: existence alone is not a live-owner proof.
    (candidate/atomic-edn! tmp dead)
    (try
      (let [r (run! cfg)
            path (:kaocha.plugin.run-receipt/path r)
            events (when path (records (:events (candidate/read-edn path))))]
        (is (map? r))
        (is (not (.exists tmp)))
        (is (= "dead" (:run-id (candidate/read-edn (io/file dir "INTERRUPTED")))))
        (is (some #(and (= "STATUS" (first %)) (= "killed" (get-in % [1 :state]))
                       (= "process-dead" (get-in % [1 :reason])) (= "dead" (get-in % [1 :id]))) events)))
      (finally (emergency-cleanup! (::receipt/dir cfg))))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest reservation-and-publication-failures-release-lease
  (doseq [v [#'candidate/publish-session! #'receipt/publish-latest!]]
    (let [dir (temp-dir) cfg (config dir)]
      (try
        (is (instance? Throwable
                       (with-redefs-fn {v (fn [& _] (throw (ex-info "publication failed" {})))}
                         #(run! cfg))))
        (is (not (.isLocked image/run-lock)))
        (is (not-any? #(= "RUN-DONE" (first %))
                      (mapcat records (filter #(.endsWith (.getName %) ".events") (file-seq (io/file dir))))))
        (is (map? @(future (try (run! cfg)
                                (finally (emergency-cleanup! (::receipt/dir cfg))))))
            "A different nREPL thread can acquire the next lease")
        (finally (emergency-cleanup! (::receipt/dir cfg)))))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest failure-before-stream-does-not-leave-an-empty-reservation
  (let [dir (temp-dir) cfg (config dir)]
    (is (instance? Throwable
                   (with-redefs [image/capture (fn [_] (throw (ex-info "snapshot failed" {})))]
                     (run! cfg))))
    (is (empty? (status/running-files dir)))
    (is (not (.isLocked image/run-lock)))
    (is (map? (run! cfg)))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest lease-covers-the-final-summary
  (let [held (atom nil) original clojure.test/do-report]
    (with-redefs [clojure.test/do-report
                  (fn [event]
                    (when (= :summary (:type event))
                      (reset! held (.isHeldByCurrentThread image/run-lock)))
                    (original event))]
      (run! (config (temp-dir))))
    (is (true? @held))
    (is (not (.isLocked image/run-lock)))))

(defn skip-fixture [dir]
  (let [root (str dir "/test") file (str root "/declared_gate_test.clj")]
    (io/make-parents file)
    (spit file "(ns declared-gate-test (:require [clojure.test :refer [deftest is]]))\n(deftest green (is true))\n(deftest another-green (is true))\n(deftest ^:ci configured-skip (throw (Exception. \"must be skipped\")))\n")
    (-> (config (str dir "/runs"))
        (assoc :kaocha/tests [{:kaocha.testable/id :unit :kaocha.testable/type :kaocha.type/clojure.test
                              :kaocha/source-paths [] :kaocha/test-paths [root]
                              :kaocha/ns-patterns [".*"] :kaocha.filter/skip-meta [:e2e :slow :pg :ci]}]))))

;; INTENT-TEST: AGENT-DECLARED-GATE-015
(deftest declared-skips-complete-the-gate
  (let [dir (temp-dir) cfg (skip-fixture dir)
        result (run! cfg) path (:kaocha.plugin.run-receipt/path result)
        r (candidate/read-edn path) done (second (last (records (:events r))))]
    (is (= :complete (:coverage r)))
    (is (= {:selected 1 :total 1} (:closure r)))
    (is (= 2 (get-in r [:totals :tests])))
    (is (= 1 (get-in r [:totals :skipped])))
    (is (= "pass" (:outcome done)))
    (is (= {:kind "full" :requested []} (:scope done)))
    (is (= "discovered-namespaces-v1" (:closure_basis done)))
    (is (= 0 (:skipped_by_focus done)))
    (is (= [{:id :declared-gate-test/configured-skip :skip-meta [:ci]}] (:declared-skips r)))
    (is (= [{:id :unit :skip-meta [:e2e :slow :pg :ci]}] (:skip-rules r)))
    ;; Identity is separately proved by a cold/watch run; isolate coverage here.
    (let [token (candidate/mark! (str dir "/runs") [] {:kind :full})
          r (assoc r :identity :exact :mode :gate)]
      (kaocha-sublime.agent-test/publish-token! (str dir "/runs") r)
      (is (= 0 (:exit (status/observe {:dir (str dir "/runs") :token token})))))))

;; INTENT-TEST: AGENT-DECLARED-GATE-015
(deftest focus-still-leaves-missing-coverage
  (let [cfg (skip-fixture (temp-dir))
        result (run! (assoc cfg :kaocha.filter/focus [:declared-gate-test/green]))
        r (candidate/read-edn (:kaocha.plugin.run-receipt/path result))]
    (is (= :partial (:coverage r)))
    (is (= :incomplete (protocol/outcome (:totals r) (:coverage r))))
    (is (= 1 (get-in r [:totals :skipped])))
    (is (= 1 (get-in r [:totals :skipped-by-focus])))))

;; INTENT-TEST: AGENT-REFUSAL-ID-016
(deftest heap-refusal-honors-launcher-id
  (let [dir (temp-dir) id "launcher-owned-heap-refusal"
        code (str "(require '[kaocha.api :as api] '[kaocha-sublime.receipt-test :as fixture])"
                  "(try (api/run (assoc (fixture/fixture-config " (pr-str dir) ")"
                  " :kaocha.plugin.run-receipt/agent? true :kaocha.plugin.run-receipt/heap-ceiling-bytes 1))"
                  " (catch clojure.lang.ExceptionInfo e (System/exit (or (:kaocha/early-exit (ex-data e)) 99))))")
        result (shell/sh "java" "-Xms64m" "-Xmx512m" "-cp" (System/getProperty "java.class.path")
                         "clojure.main" "-e" code :env (assoc (into {} (System/getenv)) "KAOCHA_RUN_ID" id))
        path (io/file dir (str id ".events"))]
    (is (= 2 (:exit result)))
    (is (.exists path))
    (when (.exists path)
      (let [events (records path)]
        (is (= ["STATUS"] (mapv first events)))
        (is (= id (get-in events [0 1 :id])))
        (is (= "heap-cap" (get-in events [0 1 :reason])))))
    (is (not (.exists (io/file dir "LATEST"))))))

(defn probe-run [targets cfg]
  (if-let [f (try (requiring-resolve 'kaocha-sublime.probe/run) (catch java.io.FileNotFoundException _ nil))]
    (let [answer (atom nil)]
      (with-out-str
        (binding [clojure.test/*test-out* *out* clojure.test/*report-counters* nil]
          (reset! answer (f targets cfg))))
      @answer)
    ;; Execute item 4's old adapter path for the red half of the regression.
    (do (doseq [n targets] (require n :reload))
        (let [r (run! (assoc cfg :kaocha.filter/focus (mapv keyword targets)))]
          {:path (:kaocha.plugin.run-receipt/path r)}))))

(def ^:dynamic *outer-fixture-body* nil)

(defn- nested-fixture [ns-name requires body]
  (let [dir (temp-dir)
        root (io/file dir "test")
        file (io/file root (str (munge ns-name) ".clj"))]
    (io/make-parents file)
    (spit file (str "(ns " ns-name " (:require [clojure.test :refer [deftest is]] "
                    requires "))\n(deftest example (is " body "))\n"))
    (-> (config (str dir "/runs"))
        (assoc-in [:kaocha/tests 0 :kaocha/source-paths] [])
        (assoc-in [:kaocha/tests 0 :kaocha/test-paths] [(str root)]))))

(defn- outer-fixture []
  (nested-fixture 'outer-probe-test "[kaocha-sublime.defects-test :as defects]"
                  "(defects/*outer-fixture-body*)"))

(defn- inner-fixture []
  (nested-fixture 'inner-probe-test "" "true"))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest a-probe-inside-a-probe-is-refused-as-nested
  (doseq [async? [false true]]
    (let [outer (outer-fixture)
          inner (assoc (inner-fixture) ::receipt/dir (::receipt/dir outer))
          answer (atom nil)
          run-inner #(probe/run '[inner-probe-test] inner)
          result (binding [*outer-fixture-body*
                           #(do (reset! answer
                                        (if async?
                                          (let [pending (future (run-inner))]
                                            (try (deref pending 5000 :timeout)
                                                 (finally (future-cancel pending))))
                                          (run-inner)))
                                true)]
                   (probe-run '[outer-probe-test] outer))
          refusal @answer
          next-run (probe-run '[inner-probe-test] inner)]
      (is (= :nested-probe (:reason refusal)) (str "async? " async?))
      (is (= :nested-probe (:reason (ex-data (:error refusal)))))
      (is (= 2 (:exit refusal)))
      (is (= 1 (:nested-probe-refusals (candidate/read-edn (:path result)))))
      (is (= 0 (:exit next-run)))
      (is (not (contains? (candidate/read-edn (:path next-run)) :nested-probe-refusals))))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest a-raw-thread-probe-is-refused-without-attribution
  (let [outer (outer-fixture)
        inner (assoc (inner-fixture) ::receipt/dir (::receipt/dir outer))
        response (promise)
        thread (doto (Thread. #(deliver response (probe/run '[inner-probe-test] inner)))
                 (.setDaemon true))
        result (binding [*outer-fixture-body*
                         #(do (.start thread)
                              (some? (deref response 5000 nil)))]
                 (probe-run '[outer-probe-test] outer))
        refusal (deref response 0 nil)]
    (.join thread 1000)
    (is (= :nested-probe (:reason refusal)))
    (is (= :nested-probe (:reason (ex-data (:error refusal)))))
    (is (= 2 (:exit refusal)))
    (is (= 0 (:exit result)))
    (is (not (contains? (candidate/read-edn (:path result)) :nested-probe-refusals)))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest warm-check-projects-nested-probe-refusals
  (let [outer (outer-fixture) inner (inner-fixture)
        run probe/run
        refusal (atom nil)
        result (atom nil)]
    (with-out-str
      (binding [clojure.test/*test-out* *out* clojure.test/*report-counters* nil
                *outer-fixture-body* #(do (reset! refusal (run! (assoc inner ::receipt/agent? true)))
                                          false)]
        (with-redefs [probe/run (fn [targets opts] (run targets (merge opts outer)))]
          (reset! result (runner/check! ["outer-probe-test"] {:reload false})))))
    (let [r @result]
      (is (= :nested-probe (:reason (ex-data @refusal))))
      (is (= "unknown" (:status r)))
      (is (= "nested-probe" (:stage r)))
      (is (= 2 (:exit r)))
      (is (= 1 (:nested-probe-refusals r)))
      (is (= 1 (get-in r [:counts :fail])))
      (is (some->> (:error r) (re-find #"clojure -J-Xms64m -J-Xmx512m -M:test"))))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest contention-without-an-active-image-is-a-protocol-error
  (let [cfg (inner-fixture)
        acquired? (.tryLock image/run-lock 5 TimeUnit/SECONDS)]
    (is acquired? "The test can acquire the JVM lock")
    (when acquired?
      (try
        (is (nil? @image/active))
        (let [refusal (probe-run '[inner-probe-test] cfg)]
          (is (= :protocol-error (:reason (ex-data (:error refusal)))))
          (is (= 2 (:exit refusal))))
        (finally (.unlock image/run-lock))))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest emergency-cleanup-releases-only-the-matching-lease
  (let [dir (temp-dir)
        other-dir (temp-dir)
        {:keys [lock channel] :as lease} (#'receipt/reserve-lock! dir)
        state {:dir (candidate/canonical dir) :lease lease}]
    (reset! image/active state)
    (try
      (emergency-cleanup! other-dir)
      (is (identical? state @image/active))
      (is (.isHeldByCurrentThread image/run-lock))
      (is (.isValid lock))
      (is (.isOpen channel))
      (emergency-cleanup! dir)
      (is (nil? @image/active))
      (is (not (.isHeldByCurrentThread image/run-lock)))
      (is (not (.isValid lock)))
      (is (not (.isOpen channel)))
      (finally (emergency-cleanup! dir)))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest nested-refusal-during-finalization-is-counted
  (let [outer (outer-fixture) inner (inner-fixture)
        finish-identity! image/finish-identity!
        finishing (promise)
        pending (atom nil)
        refusal (atom nil)]
    (try
      (let [result (with-redefs [image/finish-identity!
                                 (fn [state]
                                   (let [identity (finish-identity! state)]
                                     (deliver finishing true)
                                     (reset! refusal (deref @pending 5000 :timeout))
                                     identity))]
                     (binding [*outer-fixture-body*
                               #(do (reset! pending (future @finishing (probe/run '[inner-probe-test] inner)))
                                    true)]
                       (probe-run '[outer-probe-test] outer)))]
        (is (= :nested-probe (:reason @refusal)))
        (is (= 1 (:nested-probe-refusals (candidate/read-edn (:path result))))))
      (finally
        (deliver finishing true)
        (when-let [f @pending] (future-cancel f))))))

;; INTENT-TEST: LOOP-NESTED-PROBE-022
(deftest a-late-probe-does-not-count-against-a-different-run
  (let [outer (outer-fixture) inner (inner-fixture)
        proceed (promise)
        pending (atom nil)]
    (try
      (binding [*outer-fixture-body*
                #(do (reset! pending (future @proceed (probe/run '[inner-probe-test] inner))) true)]
        (is (= 0 (:exit (probe-run '[outer-probe-test] outer)))))
      (let [refusal (atom nil)
            result (binding [*outer-fixture-body*
                             #(do (deliver proceed true)
                                  (reset! refusal (deref @pending 5000 :timeout))
                                  true)]
                     (probe-run '[outer-probe-test] outer))]
        (is (= :nested-probe (:reason @refusal)))
        (is (= 0 (:exit result)))
        (is (not (contains? (candidate/read-edn (:path result)) :nested-probe-refusals))))
      (finally
        (deliver proceed true)
        (when-let [f @pending] (future-cancel f))))))

;; INTENT-TEST: AGENT-PROBE-RELOAD-017
;; INTENT-TEST: LOOP-RELOAD-UNMAP-013
(deftest deleted-test-vars-do-not-survive-probes
  (let [dir (temp-dir) root (str dir "/test") file (str root "/probe_deleted_test.clj")
        cfg (assoc (config (str dir "/runs")) :kaocha/tests
                   [{:kaocha.testable/id :unit :kaocha.testable/type :kaocha.type/clojure.test
                     :kaocha/source-paths [] :kaocha/test-paths [root] :kaocha/ns-patterns ["-test$"]}])
        header "(ns probe-deleted-test (:require [clojure.test :refer [deftest is]]))\n"]
    (io/make-parents file)
    (classpath/add-classpath root)
    (try
      (spit file (str header "(deftest stays (is true))\n(deftest deleted-red (is false))\n"))
      (let [r (candidate/read-edn (:path (probe-run '[probe-deleted-test] cfg)))]
        (is (= 1 (get-in r [:totals :fail]))))
      (spit file (str header "(deftest stays (is true))\n"))
      (let [r (candidate/read-edn (:path (probe-run '[probe-deleted-test] cfg)))]
        (is (= 1 (get-in r [:totals :tests])))
        (is (= 0 (get-in r [:totals :fail])))
        (is (nil? (ns-resolve 'probe-deleted-test 'deleted-red))))
      ;; Deleted green Vars also must not manufacture executed coverage.
      (spit file header)
      (probe-run '[probe-deleted-test] cfg)
      (is (nil? (ns-resolve 'probe-deleted-test 'stays)))
      (is (not (.isLocked image/run-lock)))
      (finally (emergency-cleanup! (::receipt/dir cfg))))))

;; INTENT-TEST: AGENT-PROBE-RELOAD-017
;; INTENT-TEST: AGENT-LOAD-REASON-021
(deftest mistyped-probe-is-typed-and-the-next-probe-runs
  (let [cfg (skip-fixture (temp-dir))
        bad (probe-run '[mistyped.missing-test] cfg)
        events (records (:events bad))]
    (is (= 2 (:exit bad)))
    (is (= ["RUN-START" "FAIL" "STATUS"] (mapv first events)))
    (is (= "load" (get-in events [1 1 :kind])))
    (is (= "refused" (get-in events [2 1 :state])))
    (is (= "load-error" (get-in events [2 1 :reason])))
    (is (not (.isLocked image/run-lock)))
    (let [good @(future (probe-run '[declared-gate-test] cfg))]
      (is (= 0 (:exit good)))
      (is (= "pass" (get-in (last (records (:events good))) [1 :outcome]))))))

;; INTENT-TEST: AGENT-LEASE-014
(deftest probe-retains-stream-address-if-session-publication-fails
  (let [cfg (skip-fixture (temp-dir))
        r (with-redefs [candidate/publish-session! (fn [& _] (throw (ex-info "session failed" {})))]
            (probe-run '[declared-gate-test] cfg))]
    (is (= 2 (:exit r)))
    (is (string? (:events r)))
    (when (:events r)
      (is (= ["STATUS"] (mapv first (records (:events r))))))
    (is (not (.isLocked image/run-lock)))))

;; INTENT-TEST: AGENT-ARITHMETIC-018
(deftest inconsistent-arithmetic-cannot-be-published
  (let [dir (temp-dir) cfg (skip-fixture dir) original @#'receipt/totals
        result (with-redefs-fn {#'receipt/totals (fn [r] (update (original r) :assertions inc))}
                 #(run! cfg))
        files (file-seq (io/file dir "runs"))
        events (mapcat records (filter #(.endsWith (.getName %) ".events") files))]
    (is (instance? Throwable result))
    (is (not (.exists (io/file dir "runs/LATEST"))))
    (is (not-any? #(.endsWith (.getName %) ".edn") files))
    (is (= ["RUN-START" "STATUS"] (mapv first events)))
    (is (= "protocol-error" (get-in (last events) [1 :reason])))
    (is (not (.isLocked image/run-lock)))))

;; INTENT-TEST: AGENT-ARITHMETIC-018
(deftest inconsistent-authenticated-receipt-is-never-reader-pass
  (let [{:keys [dir record] :as opts} (kaocha-sublime.agent-test/token-fixture)
        r (assoc-in record [:totals :assertions] 999)
        path (kaocha-sublime.agent-test/publish-token! dir r)
        done (protocol/done-record r path (candidate/file-hash path))
        response (status/observe opts)]
    (is (not (protocol/valid-record? :done done)))
    (is (thrown? clojure.lang.ExceptionInfo (protocol/record-line :done done)))
    (is (= 2 (:exit response)))
    (is (= :protocol-error (get-in response [:record :reason])))))

;; INTENT-TEST: AGENT-PARENT-OUTCOME-019
(deftest followup-done-carries-parent-outcome
  (doseq [[focus missing? expected]
          [[[:sample.core-test/failing] false {:outcome "fail" :fail 1 :error 0}]
           [[:sample.core-test/failing :sample.core-test/erroring] false {:outcome "error" :fail 1 :error 1}]
           [[:sample.other-test] false {:outcome "pass" :fail 0 :error 0}]
           [[:sample.other-test] true {:outcome "unknown" :fail nil :error nil}]]]
    (let [dir (temp-dir) cfg (config dir)
          primary (run! (assoc cfg :kaocha.filter/focus focus))
          parent-path (:kaocha.plugin.run-receipt/path primary)
          parent (candidate/read-edn parent-path)
          _ (when missing? (io/delete-file parent-path))
          child (run! (assoc cfg :kaocha.filter/focus [:sample.other-test]
                             :kaocha.watch/tracker {:kaocha.plugin.run-receipt/auto-followup? true
                                                    :kaocha.plugin.run-receipt/last-path parent-path}))
          path (:kaocha.plugin.run-receipt/path child)
          receipt (candidate/read-edn path)
          done (second (last (records (:events receipt))))]
      (is (= "pass" (:outcome done)))
      (is (true? (:auto_followup done)))
      (is (= (when-not missing? (:run-id parent)) (:parent done)))
      (is (= expected (:parent_outcome done)))
      ;; Completion is immutable: replay must not re-read a now-missing parent.
      (when-not missing? (io/delete-file parent-path))
      (is (= done (-> (protocol/done-record receipt path (candidate/file-hash path))
                      protocol/json
                      (json/read-str :key-fn keyword)))))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
;; INTENT-TEST: AGENT-CLOSURE-BASIS-022
;; INTENT-TEST: AGENT-OUTSIDE-SCOPE-LOAD-023
(deftest probe-scope-separates-focus-from-declared-skips
  (let [dir (temp-dir) cfg (skip-fixture dir)
        root (str dir "/test")]
    (spit (str root "/other_scope_test.clj")
          "(ns other-scope-test (:require [clojure.test :refer [deftest is]]))\n(deftest outside (is true))\n")
    ;; AGENT-OUTSIDE-SCOPE-LOAD-023: other-scope-test is skipped before load, so its var is
    ;; never discovered and is not counted in skipped-by-focus (was 1 and 2); the namespace
    ;; stays in closure and is counted in not-loaded-namespaces.
    (doseq [[targets tests focused] [['[declared-gate-test] 2 0]
                                     ['[declared-gate-test/green] 1 1]]]
      (let [answer (probe-run targets cfg) r (candidate/read-edn (:path answer))
            done (second (last (records (:events answer))))]
        (is (= 0 (:exit answer)))
        (is (= {:kind :probe :requested (mapv str targets)} (:scope r)))
        (is (= {:kind "probe" :requested (mapv str targets)} (:scope done)))
        (is (= :complete (:coverage r)))
        (is (= tests (:tests done)))
        (is (= 1 (:skipped done)) "Declared metadata skip is never focus")
        (is (= focused (:skipped_by_focus done)))
        (is (= focused (get-in r [:totals :skipped-by-focus])))
        (is (= {:selected 1 :total 2} (:closure r)))
        (is (= 1 (:not-loaded-namespaces r)))
        (is (= :discovered-namespaces-v1 (:closure-basis r)))
        (is (= "discovered-namespaces-v1" (:closure_basis done)))
        (is (= (if (= tests 1) ["declared-gate-test"] []) (:partial-namespaces r))
            "Var probes must not satisfy namespace FOLLOW")
        (let [runs (str dir "/runs")
              token (candidate/mark! runs [] {:kind :namespaces :namespaces ["declared-gate-test"]})]
          ;; Isolate scope acceptance from the separately tested image attestation.
          (kaocha-sublime.agent-test/publish-token! runs (assoc r :identity :exact))
          (is (= (if (= tests 1) 2 0) (:exit (status/observe {:dir runs :token token})))))))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest full-follow-refuses-probe-even-with-equal-denominators
  (let [{:keys [dir record] :as opts} (kaocha-sublime.agent-test/token-fixture)]
    (kaocha-sublime.agent-test/publish-token!
      dir (-> record
              (assoc :mode :probe :scope {:kind :probe :requested ["a-test"]}
                     :closure-basis :discovered-namespaces-v1)
              (assoc-in [:totals :skipped-by-focus] 0)))
    (let [answer (status/follow-result (assoc opts :follow true :timeout 0.0))]
      (is (= 2 (:exit answer)))
      (is (= :uncovered (get-in answer [:record :state])))
      (is (= :scope-missing (get-in answer [:record :reason]))))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest a-missing-var-among-valid-probe-targets-is-incomplete
  (let [cfg (skip-fixture (temp-dir))
        answer (probe-run '[declared-gate-test/green declared-gate-test/absent] cfg)
        r (candidate/read-edn (:path answer))]
    (is (= 2 (:exit answer)))
    (is (= :partial (:coverage r)))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
;; INTENT-TEST: AGENT-CLOSURE-BASIS-022
(deftest scope-extension-is-validated-without-inventing-legacy-evidence
  (let [{:keys [record]} (kaocha-sublime.agent-test/token-fixture)
        legacy (protocol/done-record record "/tmp/legacy.edn" (apply str (repeat 64 "a")))
        current (assoc legacy :scope {:kind :probe :requested ["a-test/one"]}
                              :closure_basis :discovered-namespaces-v1 :skipped_by_focus 1)]
    (is (protocol/valid-record? :done legacy))
    (is (not-any? #(contains? legacy %) [:scope :closure_basis :skipped_by_focus]))
    (is (protocol/valid-record? :done current))
    (doseq [bad [(dissoc current :scope) (dissoc current :closure_basis)
                 (dissoc current :skipped_by_focus)
                 (assoc current :closure_basis :requested-targets)
                 (assoc current :skipped_by_focus -1)
                 (assoc current :scope {:kind :probe :requested []})
                 (assoc current :scope {:kind :full :requested ["a-test"]})
                 (assoc current :scope {:kind :probe :requested [nil]})]]
      (is (not (protocol/valid-record? :done bad))))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest legacy-probe-done-cannot-satisfy-full-follow
  (let [{:keys [dir record] :as opts} (kaocha-sublime.agent-test/token-fixture)]
    (kaocha-sublime.agent-test/publish-token! dir (assoc record :mode :probe))
    (let [answer (status/follow-result (assoc opts :follow true :timeout 0.0))]
      (is (= 2 (:exit answer)))
      (is (= :scope-missing (get-in answer [:record :reason]))))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest probe-suite-omissions-are-not-declared-configuration
  (let [cfg (skip-fixture (temp-dir))
        cfg (update cfg :kaocha/tests conj (assoc (first (:kaocha/tests cfg)) :kaocha.testable/id :other))
        answer (probe-run '[declared-gate-test] cfg)
        r (candidate/read-edn (:path answer))]
    (is (= 0 (:exit answer)))
    (is (= {:selected 1 :total 1} (:closure r)) "Undiscovered suites do not invent groups")
    (is (= [:other] (get-in r [:focus-rules :skip-suites])))
    (is (not-any? #(some #{:other} (:skip %)) (:skip-rules r)))
    (is (= 2 (get-in r [:totals :tests])))
    (is (= 1 (get-in r [:totals :skipped])))
    (is (= 0 (get-in r [:totals :skipped-by-focus])))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest explicit-id-skips-are-declared-and-auditable
  (let [cfg (assoc (skip-fixture (temp-dir)) :kaocha.filter/skip [:declared-gate-test/another-green])
        r (candidate/read-edn (:kaocha.plugin.run-receipt/path (run! cfg)))]
    (is (= :complete (:coverage r)))
    (is (= 1 (get-in r [:totals :tests])))
    (is (= 2 (get-in r [:totals :skipped])))
    (is (= 0 (get-in r [:totals :skipped-by-focus])))
    (is (some #(= [:declared-gate-test/another-green] (:skip %)) (:declared-skips r)))))

;; INTENT-TEST: AGENT-REQUESTED-SCOPE-020
(deftest fail-fast-omissions-inside-a-probe-are-not-focus-skips
  (let [dir (temp-dir) cfg (skip-fixture dir)
        file (str dir "/test/fail_fast_scope_test.clj")]
    (io/delete-file (str dir "/test/declared_gate_test.clj"))
    ;; Both tests are red so the scenario holds under every order. The default
    ;; randomize plugin shuffles vars per seed; with one red and one green test,
    ;; a seed that ran the green test first left nothing to omit (red ~50%).
    (spit file "(ns fail-fast-scope-test (:require [clojure.test :refer [deftest is]]))\n(deftest red-a (is false))\n(deftest red-b (is false))\n")
    (let [answer (probe-run '[fail-fast-scope-test] (assoc cfg :kaocha/fail-fast? true))
          r (candidate/read-edn (:path answer))]
      (is (= 1 (:exit answer)))
      (is (= 1 (get-in r [:totals :fail])) "Fail-fast stopped after the first red test")
      (is (= :partial (:coverage r)))
      (is (= 0 (get-in r [:totals :skipped])))
      (is (= 0 (get-in r [:totals :skipped-by-focus])))
      (is (= 1 (:unexecuted-tests r))))))

(def ^:private wanted-source
  "(ns wanted-test (:require [clojure.test :refer [deftest is]]))\n(deftest x (is true))\n")

(defn- outside-scope-fixture
  "skip-fixture plus a requested wanted_test.clj and an unrequested sibling `file`
  holding `source`."
  [dir file source]
  (let [cfg (skip-fixture dir) root (str dir "/test")]
    (spit (str root "/wanted_test.clj") wanted-source)
    (spit (str root "/" file) source)
    cfg))

(defonce side-effects (atom 0))

(defn- probe-receipt [targets cfg]
  (let [answer (probe-run targets cfg)]
    [answer (some-> (:path answer) candidate/read-edn)]))

;; INTENT-TEST: AGENT-OUTSIDE-SCOPE-LOAD-023
(deftest a-broken-test-namespace-outside-the-request-does-not-block-the-probe
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "broken_test.clj" "(ns broken-test (:require [no.such.ns]))\n")]
    (reset! side-effects 0)
    (spit (str dir "/test/effect_test.clj")
          "(ns effect-test)\n(swap! @(requiring-resolve 'kaocha-sublime.defects-test/side-effects) inc)\n")
    (doseq [targets ['[wanted-test] '[wanted-test/x]]]
      (let [[answer r] (probe-receipt targets cfg)
            [entry] (:outside-scope-load-errors r)]
        (is (= 0 (:exit answer)) (str targets))
        (is (= :complete (:coverage r)))
        (is (= 1 (get-in r [:totals :tests])))
        (is (= 0 (get-in r [:totals :error])))
        (is (= {:selected 1 :total 4} (:closure r)) "Unrequested namespaces stay in the discovery tree")
        (is (nil? entry) "A sibling is never required, so its require failure is never seen")
        (is (= 3 (:not-loaded-namespaces r)) "broken, effect and declared-gate were skipped before load")
        (is (nil? (find-ns 'broken-test)))
        (is (= 0 @side-effects) "No top-level form of an unrequested namespace ran")))
    ;; Outside a probe (the cold suite) loading is unchanged: the broken file fails the run.
    (let [r (candidate/read-edn (:kaocha.plugin.run-receipt/path (run! cfg)))]
      (is (pos? (get-in r [:totals :error])))
      (is (not (contains? r :outside-scope-load-errors))))
    ;; check! carries the receipt's entries into the runner receipt, only when non-empty.
    (let [project (requiring-resolve 'kaocha-sublime.runner/outside-scope-load-errors)]
      (is (= [{:namespace "broken-test" :file "/x/broken_test.clj" :line 1 :message "m"}]
             (project {:outside-scope-load-errors [{:namespace "broken-test" :file "/x/broken_test.clj"
                                                    :line 1 :message "m"}]})))
      (is (nil? (project {})))
      (is (nil? (project {:outside-scope-load-errors []}))))))

;; INTENT-TEST: AGENT-OUTSIDE-SCOPE-LOAD-023
(deftest an-unreadable-namespace-outside-the-request-is-named-not-run
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "eof_test.clj" "(ns eof-test\n")]
    (doseq [targets ['[wanted-test] '[wanted-test/x]]]
      (let [[answer r] (probe-receipt targets cfg)
            [entry & more] (:outside-scope-load-errors r)]
        (is (= 0 (:exit answer)) (str targets))
        (is (= :complete (:coverage r)))
        (is (= 1 (get-in r [:totals :tests])))
        (is (= 0 (get-in r [:totals :error])))
        (is (= {:selected 1 :total 3} (:closure r)))
        (is (nil? more))
        (is (= (candidate/canonical (str dir "/test/eof_test.clj")) (:file entry)))
        (is (not (contains? entry :namespace)) "An unreadable ns form names no namespace")
        (is (string? (:message entry)))))))

;; INTENT-TEST: AGENT-REQUESTED-TWIN-024
(deftest a-requested-namespaces-unreadable-twin-still-fails
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "dup_test.cljc" "(ns dup-test\n")
        twin (io/file dir "test/dup_test.cljc")]
    (spit (io/file dir "test/dup_test.clj")
          "(ns dup-test (:require [clojure.test :refer [deftest is]]))\n(deftest x (is true))\n")
    (let [[answer r] (probe-receipt '[dup-test] cfg)]
      (is (= 1 (:exit answer)))
      (is (some (fn [[event failure]]
                  (and (= "FAIL" event) (= "load" (:kind failure))
                       (= (candidate/canonical twin) (:file failure))))
                (records (:events answer))))
      (is (empty? (:outside-scope-load-errors r))))))

(deftest an-unreadable-copy-under-another-test-path-still-fails
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "dup_path_test.clj"
                                  "(ns dup-path-test (:require [clojure.test :refer [deftest is]]))\n(deftest x (is true))\n")
        other (str dir "/other-test")
        copy (io/file other "dup_path_test.clj")
        cfg (update-in cfg [:kaocha/tests 0 :kaocha/test-paths] conj other)]
    (io/make-parents copy)
    (spit copy "(ns dup-path-test\n")
    (let [[answer r] (probe-receipt '[dup-path-test] cfg)]
      (is (= 1 (:exit answer)))
      (is (some #(and (= :load (:kind %))
                      (= (candidate/canonical copy) (:file %)))
                (:failures r)))
      (is (empty? (:outside-scope-load-errors r))))))

(deftest outside-scope-file-requires-proof
  (let [dir (temp-dir)
        root (io/file dir "test")
        nested (io/file root "nested")
        path #(.toPath (io/file %))]
    (doseq [[roots requested-bases file expected]
          [[[root] #{"wanted_test"} (io/file root "sibling_test.clj") true]
           [[root] #{"wanted_test"} (io/file root "wanted_test.cljc") false]
           [[root] #{"wanted_test"} (io/file dir "test-other/wanted_test.clj") false]
           [[root] #{"wanted_test"} nil false]
           [[root nested] #{"wanted_test"} (io/file nested "wanted_test.clj") false]
           [[nested root] #{"nested/wanted_test"} (io/file nested "wanted_test.clj") false]
           [[root nested] #{"wanted_test"} (io/file nested "sibling_test.clj") true]
           [[root] #{"wanted_test"} (io/file root "ambiguous") false]
           [[root nil] #{"wanted_test"} (io/file root "sibling_test.clj") false]]]
      (is (= expected (#'receipt/outside-scope-file? (map #(some-> % path) roots)
                                                     requested-bases (some-> file path)))
          (str roots " " requested-bases " " file)))))

(deftest a-requested-unreadable-namespace-still-fails
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "eof_test.clj" "(ns eof-test\n")
        answer (probe-run '[eof-test] cfg)]
    (is (= 2 (:exit answer)))
    (is (some (fn [[event failure]]
                (and (= "FAIL" event) (= "load" (:kind failure))
                     (= (candidate/canonical (io/file dir "test/eof_test.clj")) (:file failure))))
              (records (:events answer))))))

(deftest a-requested-namespace-with-a-mismatched-file-has-partial-coverage
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "foo_test.clj"
                                  "(ns bar-test (:require [clojure.test :refer [deftest is]]))\n(deftest x (is true))\n")
        targets '[wanted-test bar-test]
        answer (probe-run targets cfg)]
    (is (= 2 (:exit answer)))
    (is (some (fn [[event status]]
                (and (= "STATUS" event) (= "load-error" (:reason status))))
              (records (:events answer))))
    ;; Let reload resolve bar-test from a source path. The unreadable test-path
    ;; file still cannot provide coverage for bar-test under Kaocha discovery.
    (let [src (io/file dir "src")
          bar-file (io/file src "bar_test.clj")
          cfg (assoc-in cfg [:kaocha/tests 0 :kaocha/source-paths] [(str src)])]
      (io/make-parents bar-file)
      (spit bar-file "(ns bar-test)\n")
      (spit (io/file dir "test/foo_test.clj") "(ns bar-test\n")
      (let [[answer r] (probe-receipt targets cfg)]
        (is (= 2 (:exit answer)))
        (is (= :partial (:coverage r)))
        (is (= 1 (get-in r [:totals :pass])))))))

;; INTENT-TEST: AGENT-OUTSIDE-SCOPE-LOAD-023
(deftest a-requested-broken-namespace-still-fails
  (let [dir (temp-dir)
        cfg (outside-scope-fixture dir "broken_test.clj" "(ns broken-test (:require [no.such.ns]))\n")
        answer (probe-run '[broken-test] cfg)
        events (records (:events answer))]
    (is (not= 0 (:exit answer)))
    (is (some #(and (= "FAIL" (first %)) (= "load" (get-in % [1 :kind]))) events))
    (is (not (.isLocked image/run-lock)))))

(defn- configured-probe-fixture [tests options files]
  (let [dir (temp-dir)
        root (io/file dir "test")
        config-file (io/file dir "tests.edn")]
    (.mkdirs root)
    (doseq [[name source] files]
      (spit (io/file root name) source))
    (spit config-file
          (str "#kaocha/v1 "
               (pr-str (assoc options :tests (mapv #(assoc % :test-paths [(str root)]
                                                         :source-paths [(str root)])
                                                  tests)))))
    {:all-suites? true :config-file (str config-file) ::receipt/dir (str dir "/runs")}))

;; INTENT-TEST: LOOP-KAOCHA-SELECTION-057
(deftest configured-probe-keeps-suite-selection-and-ordered-reloads
  (let [cfg (configured-probe-fixture
             [{:id :unit :ns-patterns ["^unrelated-unit-test$"]}
              {:id :fast :ns-patterns ["^ordered-fast-test$"]}]
             {:fail-fast? true}
             {"ordered_source.clj" "(ns ordered-source) (def value 1)"
              "ordered_fast_test.clj"
              (str "(ns ordered-fast-test (:require [ordered-source :refer [value]]"
                   " [clojure.test :refer [deftest is]]))"
                   " (deftest sees-latest (is (= 1 value)))")})
        [answer receipt] (probe-receipt '[ordered-fast-test] cfg)]
    (is (= 0 (:exit answer)))
    (is (= {"ordered-fast-test" [:fast]} (:probe-target-suites receipt)))
    (is (false? (:kaocha/fail-fast? (:result answer))))
    (is (= 1 (get-in receipt [:totals :tests])))
    (let [source-file (io/file (.getParentFile (io/file (:config-file cfg))) "test/ordered_source.clj")]
      (spit source-file "(ns ordered-source) (def value 2)")
      (let [[answer receipt] (probe-receipt '[ordered-source ordered-fast-test missing.ns] cfg)]
        (is (= 1 (:exit answer)) (str "The test observes the reloaded source Var. " (:error answer)))
        (is (= 1 (get-in receipt [:totals :fail])))
        (is (= ["ordered-source" "missing.ns"] (:probe-unmatched-targets receipt)))))))

(def ^:dynamic *configured-hook-log* nil)
(def ^:dynamic *configured-hook-failure* nil)

(defn configured-pre-load [cfg]
  (when (= :load *configured-hook-failure*)
    (throw (ex-info "fixture loading failed" {})))
  cfg)

(defn configured-pre-test [testable _plan]
  (when (= :configured-hook-test/example (:kaocha.testable/id testable))
    (swap! *configured-hook-log* conj :pre-test)
    (when (= :run *configured-hook-failure*)
      (throw (ex-info "fixture pre-test failed" {:reason :project-guard}))))
  testable)

;; INTENT-TEST: LOOP-KAOCHA-HOOKS-058
(deftest configured-probe-reports-test-hook-failure-and-load-uncertainty
  (let [cfg (configured-probe-fixture
             [{:id :unit}]
             {:plugins [:kaocha.plugin/hooks]
              :kaocha.hooks/pre-load ['kaocha-sublime.defects-test/configured-pre-load]
              :kaocha.hooks/pre-test ['kaocha-sublime.defects-test/configured-pre-test]}
             {"configured_hook_test.clj"
              "(ns configured-hook-test (:require [clojure.test :refer [deftest is]]))
               (deftest example (is true))"})]
    (doseq [[phase exit log] [[nil 0 [:pre-test]] [:run 1 [:pre-test]] [:load 2 []]]]
      (binding [*configured-hook-log* (atom [])
                *configured-hook-failure* phase]
        (let [answer (probe-run '[configured-hook-test] cfg)]
          (is (= exit (:exit answer)) (str (:error answer)))
          (is (= log @*configured-hook-log*)))))))

;; INTENT-TEST: LOOP-JOINED-065
(deftest joined-callback-fails-probe
  (doseq [[n callback] [['thread-probe-test "(doto (Thread. (fn [] (is false))) .start .join)"]
                        ['future-probe-test "@(future (is false))"]]]
    (let [cfg (nested-fixture n "" (str "(do " callback " true)"))
          answer (probe-run [n] cfg)
          r (some-> (:path answer) slurp clojure.edn/read-string)]
      (is (= 1 (:exit answer)) (str n))
      (is (= {:pass 1 :fail 1 :assertions 2} (select-keys (:totals r) [:pass :fail :assertions])))
      (is (= 1 (count (:failures r))))
      (is (= :fail (get-in r [:tests 0 :outcome]))))))

;; INTENT-TEST: LOOP-DISPATCH-066
(deftest pulls-next-job
  (let [dir (temp-dir)
        jobs (mapv #(str "example-" % "-test") (range 20))
        started (promise)
        release (promise)
        slow (future (batch/drain! dir jobs (fn [n] (deliver started n) (deref release 5000 nil)
                                              {:worker "slow"})))]
    (try
      (is (= (first jobs) (deref started 3000 nil)))
      (batch/drain! dir jobs (fn [_] {:worker "fast"}))
      (finally (deliver release true)))
    @slow
    (doseq [[i job] (map-indexed vector jobs)]
      (let [result (json/read-str (slurp (io/file dir (str i ".json"))))]
        (is (= job (result "target")))
        (is (= (if (zero? i) "slow" "fast") (result "worker")))))))
