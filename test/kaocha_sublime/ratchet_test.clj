(ns kaocha-sublime.ratchet-test
  (:require [clojure.edn :as edn]
            [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :refer [deftest is testing]]
            [kaocha-sublime.ratchet :as r]))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest the-redefs-ratchet-bites
  (let [base {"test/a_test.clj" 2}]
    (is (empty? (r/verdicts :redefs base base)))
    (is (seq (r/verdicts :redefs base {"test/a_test.clj" 3})))
    (is (seq (r/verdicts :redefs base (assoc base "test/b_test.clj" 1))))
    (is (str/includes? (str (r/verdicts :redefs base {"test/a_test.clj" 1})) "Lower it to 1")))
  (let [count! #(r/count-uses (:symbols (r/kinds :redefs)) %)]
    (is (= 3 (count! "(with-redefs [a 1] x)\n(with-redefs-fn {} f)\n(alter-var-root #'v inc)")))
    (doseq [text ["(defn f \"uses with-redefs\" [] 1)" "(f) ; with-redefs here"
                  "#_(with-redefs [a 1] x)" "(my-with-redefs x)" "(other/with-redefs x)"]]
      (is (zero? (count! text))))))

;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest the-dynamic-resolve-ratchet-bites
  (let [allow {"src/a.clj" {:max 1 :reason "boundary"}}]
    (is (empty? (r/verdicts :dynamic-resolve allow {"src/a.clj" 1})))
    (is (seq (r/verdicts :dynamic-resolve allow {"src/a.clj" 2})))
    (is (seq (r/verdicts :dynamic-resolve allow {"src/a.clj" 1 "src/b.clj" 1})))
    (is (str/includes? (str (r/verdicts :dynamic-resolve allow {})) "Lower it to 0"))
    (doseq [reason [nil "" "  "]]
      (is (seq (r/verdicts :dynamic-resolve {"src/a.clj" {:max 1 :reason reason}} {"src/a.clj" 1})))))
  (let [count! #(r/count-uses (:symbols (r/kinds :dynamic-resolve)) %)]
    (is (= 3 (count! "(requiring-resolve 'a/b)\n(ns-resolve *ns* 'x)\n(resolve 'y)\n;; (requiring-resolve 'commented)")))
    (doseq [text ["(resolve-path x) (my-requiring-resolve x) (def requiring-resolver 1)"
                  "(defn f \"uses requiring-resolve\" [] 1)" "(f 1) ; requiring-resolve inline"
                  "#_(requiring-resolve 'x)" "(other/resolve x)"]]
      (is (zero? (count! text))))
    (doseq [text ["(map clojure.core/requiring-resolve syms)" "(#'requiring-resolve 'foo/bar)"
                  "(map resolve symbols)" "( resolve 'foo)" "#?(:bb nil :clj (requiring-resolve 'x))"]]
      (is (= 1 (count! text))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest ratchet-reader-conditional-branches-count-once
  (doseq [[kind sym] [[:redefs "with-redefs"] [:dynamic-resolve "requiring-resolve"]]]
    (let [count! #(r/count-uses (:symbols (r/kinds kind)) (str/replace % "USE" sym))]
      (testing "growth in a smaller platform branch increases the exact count"
        (is (= 3 (count! "#?(:clj (do (USE) (USE)) :bb (USE))")))
        (is (= 4 (count! "#?(:clj (do (USE) (USE)) :bb (do (USE) (USE)))"))))
      (is (zero? (count! "#?(:clj (do ; (USE)\n \"(USE)\" (defn f \"(USE)\" [] nil)) :bb (do #_(USE) nil))"))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest fixture-scan-and-exclusions
  (is (= {"src/sample/core.cljc" 2 "test/sample/core_test.clj" 1}
         (r/scan {:root "fixtures/ratchet" :symbols (:symbols (r/kinds :redefs))})))
  (is (= {"src/sample/core.cljc" 1 "test/sample/core_test.clj" 1 "bb-src/job.bb" 1}
         (r/scan {:root "fixtures/ratchet" :symbols (:symbols (r/kinds :dynamic-resolve))})))
  (is (= {"src/sample/core.cljc" 2}
         (r/scan {:root "fixtures/ratchet" :exclude ["test/sample/core_test.clj"]
                  :symbols (:symbols (r/kinds :redefs))}))))

(defn with-fixture [f]
  (let [root (.toFile (java.nio.file.Files/createTempDirectory "ratchet-test-" (make-array java.nio.file.attribute.FileAttribute 0)))
        base (.toPath (io/file "fixtures/ratchet"))]
    (try
      (doseq [file (file-seq (.toFile base)) :when (.isFile file)]
        (let [target (io/file root (str (.relativize base (.toPath file))))]
          (io/make-parents target) (io/copy file target)))
      (f root)
      (finally (doseq [file (reverse (file-seq root))] (io/delete-file file true))))))

(defn init! [root & args]
  (apply shell/sh "bin/ratchet-init" "--root" (str root) args))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest generator-writes-green-and-mutations-bite
  (with-fixture
    (fn [root]
      (is (= 0 (:exit (init! root "--write"))))
      (doseq [kind [:redefs :dynamic-resolve]]
        (is (:ok? (r/check {:root root :ratchet kind}))))
      (is (.isFile (io/file root "test/sample/ratchets_test.clj")))
      (spit (io/file root "src/sample/core.cljc") "\n(with-redefs [x 1] x)" :append true)
      (let [result (r/check {:root root :ratchet :redefs})]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "src/sample/core.cljc")))
      (spit (io/file root "dev/plain.cljs") "\n(requiring-resolve 'a/b)" :append true)
      (is (false? (:ok? (r/check {:root root :ratchet :dynamic-resolve}))))
      (let [baseline (io/file root "quality/with-redefs/baseline.edn")]
        (spit baseline "^{:dirs [\"test\"] :exclude [\"test/sample/core_test.clj\"]} {}")
        (is (:ok? (r/check {:root root :ratchet :redefs})))
        (is (= {} (edn/read-string (slurp baseline))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest generator-read-only-refusal-and-parse-errors
  (with-fixture
    (fn [root]
      (is (= 0 (:exit (init! root "--json"))))
      (is (not (.exists (io/file root "quality"))))
      (is (= 0 (:exit (init! root "--write" "--dirs" "src"))))
      (is (:ok? (r/check {:root root :ratchet :redefs})))
      (let [before (slurp (io/file root "quality/with-redefs/baseline.edn"))
            again (init! root "--write")]
        (is (= 2 (:exit again)))
        (is (str/includes? (:err again) "ratchet-init/exists"))
        (is (= before (slurp (io/file root "quality/with-redefs/baseline.edn")))))
      (spit (io/file root "src/broken.clj") "(unclosed")
      (let [result (init! root "--json")]
        (is (= 2 (:exit result)))
        (is (str/includes? (:out result) "\"parse_errors\":1"))
        (is (str/includes? (:out result) "src/broken.clj")))
      (is (false? (:ok? (r/check {:root root :ratchet :redefs})))))))
