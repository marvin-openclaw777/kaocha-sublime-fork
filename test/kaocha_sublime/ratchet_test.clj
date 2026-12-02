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
(declare with-fixture)

(deftest fixture-scan-and-exclusions
  (with-fixture
    (fn [root]
      (is (= {"src/sample/core.cljc" 2 "test/sample/core_test.clj" 1}
             (r/scan {:root root :symbols (:symbols (r/kinds :redefs))})))
      (is (= {"src/sample/core.cljc" 1 "test/sample/core_test.clj" 1 "bb-src/job.bb" 1}
             (r/scan {:root root :symbols (:symbols (r/kinds :dynamic-resolve))})))
      (is (= {"src/sample/core.cljc" 2}
             (r/scan {:root root :exclude ["test/sample/core_test.clj"]
                      :symbols (:symbols (r/kinds :redefs))}))))))

(defn git! [root & args]
  (let [result (apply shell/sh "git" "-C" (str root) args)]
    (assert (zero? (:exit result)) (str "fixture git failed: " result))
    result))

(defn bin [name]
  (let [file (.getCanonicalFile (io/file "bin" name))]
    (assert (.isFile file) (str "Run tests from the repository root; missing " file))
    (str file)))

(defn with-fixture [f]
  (let [root (.toFile (java.nio.file.Files/createTempDirectory "ratchet-test-" (make-array java.nio.file.attribute.FileAttribute 0)))
        base (.toPath (io/file "fixtures/ratchet"))]
    (try
      (doseq [file (file-seq (.toFile base)) :when (.isFile file)]
        (let [target (io/file root (str (.relativize base (.toPath file))))]
          (io/make-parents target) (io/copy file target)))
      (git! root "init" "-q")
      (git! root "add" "-A")
      (git! root "-c" "user.name=t" "-c" "user.email=t@t" "commit" "-qm" "x")
      (f root)
      (finally (doseq [file (reverse (file-seq root))] (io/delete-file file true))))))

(defn init! [root & args]
  (apply shell/sh (bin "ratchet-init") "--root" (str root) args))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest generator-writes-green-and-mutations-bite
  (with-fixture
    (fn [root]
      (let [result (init! root "--write")]
        (is (= 0 (:exit result)))
        (is (str/includes? (:out result) "io.github.realgenekim/kaocha-sublime-ratchet"))
        (is (str/includes? (:out result) ":git/url \"https://github.com/realgenekim/kaocha-sublime\"")))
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
      (let [paths #(set (map str (file-seq root)))
            before (paths)]
        (is (= 0 (:exit (init! root "--json"))))
        (is (= before (paths))))
      (is (= 0 (:exit (init! root "--write" "--dirs" "src"))))
      (is (:ok? (r/check {:root root :ratchet :redefs})))
      (let [result (init! root)]
        (is (zero? (:exit result)))
        (is (str/includes? (:out result) "would-write")))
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

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest check-rejects-missing-and-empty-scopes
  (with-fixture
    (fn [root]
      (spit (io/file root "limits.edn") "^{:dirs [\"scr\"]} {}")
      (doseq [kind [:redefs :dynamic-resolve]]
        (let [result (r/check {:root root :ratchet kind :data-file "limits.edn"})]
          (is (false? (:ok? result)))
          (is (str/includes? (str (:verdicts result)) "configured dir scr matched 0 files")))
        (let [result (r/check {:root root :ratchet kind :data-file "limits.edn" :dirs ["dev" "scr"]})]
          (is (false? (:ok? result)))
          (is (str/includes? (str (:verdicts result)) "configured dir scr matched 0 files")))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest metadata-and-alias-coverage
  (doseq [[kind sym] [[:redefs "with-redefs"] [:dynamic-resolve "resolve"]]]
    (let [count! #(r/count-uses (:symbols (r/kinds kind)) (str/replace % "USE" sym))]
      (is (= 2 (count! "^{:example USE :nested {:value clojure.core/USE}} f")))
      (is (= 1 (count! "^{:example USE} (f)")))
      (is (zero? (count! "(ns sample (:require [clojure.core :as core])) (core/USE)")))
      ;; Bare targets in the declaration count; the renamed call adds none.
      (is (= (count! "(ns sample (:require [clojure.core :refer [USE] :rename {USE renamed}]))")
             (count! "(ns sample (:require [clojure.core :refer [USE] :rename {USE renamed}])) (renamed)"))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest scan-skips-symlink-directories
  (with-fixture
    (fn [root]
      (is (zero? (:exit (init! root "--write"))))
      (let [links [["src/link.cljc" "sample/core.cljc"] ["src2" "src"]]]
        (doseq [[path target] links]
          (java.nio.file.Files/createSymbolicLink
           (.toPath (io/file root path)) (.toPath (io/file target))
           (make-array java.nio.file.attribute.FileAttribute 0)))
        (try
          (git! root "add" "-A")
          (let [found (r/scan {:root root :symbols (:symbols (r/kinds :redefs))})]
            (is (= {"src/sample/core.cljc" 2 "test/sample/core_test.clj" 1} found))
            (is (= ["src/link.cljc" "src2"] (:skipped-links (meta found))))
            (is (:ok? (r/check {:root root :ratchet :redefs}))))
          (let [result (shell/sh (bin "ratchet-census") (str root))
                rows (str/split-lines (:out result))]
            (is (zero? (:exit result)))
            (is (str/ends-with? (first rows) "\tskipped_links"))
            (is (str/ends-with? (second rows) "\t2")))
          (finally
            (doseq [[path _] links]
              (java.nio.file.Files/delete (.toPath (io/file root path))))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest generator-preflights-all-targets
  (with-fixture
    (fn [root]
      (let [target (io/file root "test/sample/ratchets_test.clj")]
        (spit target "; keep me")
        (let [before (set (map str (file-seq root)))
              result (init! root "--write")]
          (is (= 2 (:exit result)))
          (is (not (re-find #"(?m)^write " (:out result))))
          (is (= before (set (map str (file-seq root)))))
          (is (= "; keep me" (slurp target))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest census-redacts-credentials
  (with-fixture
    (fn [root]
      (doseq [[url expected] [["https://x-access-token:SECRET123@github.com/a/b.git" "https://github.com/a/b.git"]
                              ["https://SECRET123@github.com/a/b.git" "https://github.com/a/b.git"]
                              ["https://host/a?token=SECRET123#SECRET123" "https://host/a"]
                              ["https://host/a#SECRET123" "https://host/a"]
                              ["https://user:SECRET123@host/a?SECRET123#SECRET123" "https://host/a"]
                              ["//user:SECRET123@host/a?SECRET123" "//host/a"]
                              ["git@github.com:a/b.git" "git@github.com:a/b.git"]]]
        (git! root "config" "remote.origin.url" url)
        (let [result (shell/sh (bin "ratchet-census") (str root))]
          (is (zero? (:exit result)))
          (is (not (str/includes? (str (:out result) (:err result)) "SECRET123")))
          (is (= expected (second (str/split (second (str/split-lines (:out result))) #"\t")))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest census-errors-and-git-fallback
  (with-fixture
    (fn [root]
      (let [result (shell/sh (bin "ratchet-census") (str (io/file root "missing"))
                             (str (io/file root "deps.edn")) (str root))
            rows (str/split-lines (:out result))]
        (is (= 1 (:exit result)))
        (is (= 4 (count rows)))
        (is (str/includes? (nth rows 1) "error"))
        (is (str/includes? (nth rows 2) "error"))
        (is (re-find #"\t-\t[0-9a-f]+\t" (last rows))))
      (spit (io/file root "src/broken.clj") "(unclosed")
      (with-fixture
        (fn [other]
          (let [result (shell/sh (bin "ratchet-census") (str root) (str other))]
            (is (= 1 (:exit result)))
            (is (= 3 (count (str/split-lines (:out result)))))
            (is (str/includes? (:err result) "src/broken.clj")))))
      (let [result (shell/sh "bb" "-cp" "ratchet/src:ratchet/bb" "-e"
                            "(require '[kaocha-sublime.ratchet-cli :as cli] '[clojure.java.shell :as shell]) (with-redefs [shell/sh (fn [& _] (throw (java.io.IOException. \"missing git\")))] (assert (= \"-\" (cli/git-value \".\" \"config\" \"remote.origin.url\"))))")]
        (is (zero? (:exit result)) (:err result))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest scanner-utf8-and-config-errors
  (with-fixture
    (fn [root]
      (spit (io/file root "src/unicode.clj") "^{:é resolve} café" :encoding "UTF-8")
      (is (= 1 (get (r/scan {:root root :symbols #{"resolve"}}) "src/unicode.clj")))
      (let [result (r/check {:root root :ratchet :redefs :data-file "missing.edn"})]
        (is (false? (:ok? result)))
        (is (= {} (:parse-errors result)))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest cli-is-bb-only
  (is (nil? (io/resource "kaocha_sublime/ratchet_cli.clj"))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest git-file-set
  (with-fixture
    (fn [root]
      (is (zero? (:exit (init! root "--write"))))
      (spit (io/file root "src/new.clj") "(with-redefs)")
      (spit (io/file root ".gitignore") "src/ignored.clj\n")
      (spit (io/file root "src/ignored.clj") "(with-redefs)")
      (let [found (r/scan {:root root :symbols #{"with-redefs"}})]
        (is (= 1 (get found "src/new.clj")))
        (is (nil? (get found "src/ignored.clj")))
        (is (false? (:ok? (r/check {:root root :ratchet :redefs})))))
      (doseq [extension ["clj" "cljc" "cljs" "bb"]]
        (let [file (io/file root (str "nested/src/deep/a." extension))]
          (io/make-parents file)
          (spit file "(with-redefs)")))
      (is (= {"src/deep/a.bb" 1 "src/deep/a.clj" 1 "src/deep/a.cljc" 1 "src/deep/a.cljs" 1}
             (r/scan {:root (io/file root "nested") :symbols #{"with-redefs"}})))
      (is (= (r/scan {:root root :dirs ["src"] :symbols #{"with-redefs"}})
             (r/scan {:root root :dirs ["src" "src"] :symbols #{"with-redefs"}}))))))

;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest local-symbol-names-count
  (is (= 1 (r/count-uses #{"resolve"} "(fn [resolve reject] nil)")))
  (is (empty? (r/verdicts :dynamic-resolve
                         {"src/a.cljs" {:max 1 :reason "Promise callback local named resolve."}}
                         {"src/a.cljs" 1}))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest submodules-are-reported
  (with-fixture
    (fn [root]
      (with-fixture
        (fn [other]
          (is (zero? (:exit (init! root "--write"))))
          (git! root "-c" "protocol.file.allow=always" "submodule" "add" (str other) "sub")
          (let [found (r/scan {:root root :symbols (:symbols (r/kinds :redefs))})]
            (is (= {"src/sample/core.cljc" 2 "test/sample/core_test.clj" 1} found))
            (is (= ["sub"] (:skipped-submodules (meta found))))
            (is (:ok? (r/check {:root root :ratchet :redefs})))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest git-scope-errors-before-writes
  (doseq [[scope message typed args]
          [[:missing "configured dir scr matched 0 files" "ratchet-init/missing-dir scr" ["--dirs" "scr"]]
           [:empty "matched 0 Clojure files" "ratchet-init/empty-scan" []]
           [:plain "not a git repository" "ratchet-init/not-a-repo" []]]]
    (with-fixture
      (fn [root]
        (case scope
          :empty (do (git! root "rm" "-r" ".")
                     (spit (io/file root "README") "empty repo"))
          :plain (do
                   (doseq [file (reverse (file-seq (io/file root ".git")))]
                     (io/delete-file file true))
                   (is (not (zero? (:exit (shell/sh "git" "-C" (str root) "rev-parse" "--is-inside-work-tree"))))))
          nil)
        (spit (io/file root "limits.edn") "{}")
        (let [before (set (map str (file-seq root)))
              result (apply init! root "--write" args)]
          (is (= 2 (:exit result)) (str result))
          (is (str/includes? (:err result) typed))
          (is (= before (set (map str (file-seq root))))))
        (doseq [kind [:redefs :dynamic-resolve]]
          (let [result (r/check (cond-> {:root root :ratchet kind :data-file "limits.edn"}
                                 (= scope :missing) (assoc :dirs ["scr"])))]
            (is (false? (:ok? result)))
            (is (str/includes? (str (:verdicts result)) message))))
        (when (not= scope :missing)
          (let [result (shell/sh (bin "ratchet-census") (str root))]
            (is (= 1 (:exit result)))
            (is (str/includes? (:out result) message))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest git-failures-and-unreadable-files
  (with-fixture
    (fn [root]
      (spit (io/file root "limits.edn") "{}")
      (let [sh shell/sh]
        (doseq [missing? [true false]]
          (with-redefs [shell/sh (fn [& args]
                                  (cond
                                    missing? (throw (java.io.IOException. "missing git"))
                                    (some #{"ls-files"} args) {:exit 1 :err "index broken"}
                                    :else (apply sh args)))]
            (let [result (r/check {:root root :ratchet :redefs :data-file "limits.edn"})]
              (is (false? (:ok? result)))
              (is (str/includes? (str (:verdicts result)) "git ls-files failed:"))))))
      ;; A deleted tracked file remains listed, but cannot be read.
      (io/delete-file (io/file root "src/sample/core.cljc"))
      (let [result (r/check {:root root :ratchet :redefs :data-file "limits.edn"})]
        (is (false? (:ok? result)))
        (is (contains? (:parse-errors result) "src/sample/core.cljc")))
      (let [result (init! root "--write")]
        (is (= 2 (:exit result)))
        (is (str/includes? (:err result) "ratchet-init/parse-error"))))))
