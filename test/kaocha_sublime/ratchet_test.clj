(ns kaocha-sublime.ratchet-test
  (:require [clojure.edn :as edn]
            [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :as t :refer [deftest is testing]]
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
  (doseq [[entry-kind rejected?] [[:boundary true] [:debt false]]]
    (is (= rejected?
           (boolean (seq (r/verdicts :dynamic-resolve
                                    {"src/a.clj" {:max 1 :kind entry-kind
                                                  :reason "baselined 2026-12-02 by ratchet-init"}}
                                    {"src/a.clj" 1}))))))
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
  (let [result (apply shell/sh "git" "--no-replace-objects" "-c" "core.fsmonitor=false"
                      "-c" "user.name=t" "-c" "user.email=t@t" "-c" "commit.gpgsign=false"
                      "-C" (str root) (concat args [:env (r/git-env root)]))]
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
      (git! root "-c" "commit.gpgsign=false" "-c" "user.name=t" "-c" "user.email=t@t" "commit" "-qm" "x")
      (f root)
      (finally (doseq [file (reverse (file-seq root))] (io/delete-file file true))))))

(defn init! [root & args]
  (apply shell/sh (bin "ratchet-init") "--root" (str root) args))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(defn adopt! [root & args]
  (doseq [[only kind] [["redefs" :redefs] ["resolve" :dynamic-resolve]]]
    (let [result (apply init! root "--only" only args)
          target (io/file root (:data-file (r/kinds kind)))]
      (is (zero? (:exit result)) (str result))
      (io/make-parents target)
      (spit target (:out result))))
  (git! root "add" "quality"))

(deftest generator-prints-green-and-staged-mutations-bite
  (with-fixture
    (fn [root]
      (let [result (init! root)]
        (is (= 0 (:exit result)))
        (is (str/includes? (:out result) ";; ==== quality/with-redefs/baseline.edn ===="))
        (is (str/includes? (:out result) ";; ==== quality/requiring-resolve/allowlist.edn ===="))
        (is (str/includes? (:err result) "(ns sample.ratchets-test"))
        (is (str/includes? (:err result) ":config-in-ns"))
        (is (str/includes? (:err result) "io.github.realgenekim/kaocha-sublime-ratchet"))
        (is (str/includes? (:err result) ":git/url \"https://github.com/realgenekim/kaocha-sublime\"")))
      (adopt! root)
      (doseq [kind [:redefs :dynamic-resolve]]
        (is (:ok? (r/check {:root root :ratchet kind}))))
      (doseq [entry (vals (edn/read-string (slurp (io/file root "quality/requiring-resolve/allowlist.edn"))))]
        (is (= :debt (:kind entry)))
        (is (re-find #"baselined by ratchet-init.*\d{4}-\d{2}-\d{2}" (:reason entry))))
      (spit (io/file root "src/sample/core.cljc") "\n(with-redefs) (with-redefs) (with-redefs)" :append true)
      (is (= 2 (get (:found (r/check {:root root :ratchet :redefs})) "src/sample/core.cljc")))
      (is (:ok? (r/check {:root root :ratchet :redefs})))
      (git! root "add" "src")
      (let [result (r/check {:root root :ratchet :redefs})]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "src/sample/core.cljc")))
      (spit (io/file root "dev/plain.cljs") "\n(requiring-resolve 'a/b)" :append true)
      (git! root "add" "dev")
      (is (false? (:ok? (r/check {:root root :ratchet :dynamic-resolve}))))
      (let [baseline (io/file root "quality/with-redefs/baseline.edn")]
        (spit baseline "^{:dirs [\"dev\"]} {}")
        (git! root "add" "quality")
        (is (:ok? (r/check {:root root :ratchet :redefs})))
        (spit baseline "^{:dirs [\"scr\"]} {}")
        (is (:ok? (r/check {:root root :ratchet :redefs})))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(defn snapshot [root]
  (into (sorted-map)
        (for [file (file-seq root)]
          [(str file) (if (.isDirectory file) :dir
                         (vec (.digest (java.security.MessageDigest/getInstance "SHA-256")
                                       (java.nio.file.Files/readAllBytes (.toPath file)))))])))


(deftest init-never-writes
  (with-fixture
    (fn [root]
      (let [outside (io/file root "outside")
            repo (io/file root "repo")]
        (.mkdir outside)
        (.mkdir repo)
        (git! repo "init" "-q")
        (.mkdir (io/file repo "src"))
        (spit (io/file repo "src/a.clj") "(with-redefs)")
        (git! repo "add" "src")
        (java.nio.file.Files/createSymbolicLink
         (.toPath (io/file repo "quality")) (.toPath outside)
         (make-array java.nio.file.attribute.FileAttribute 0))
        (try
          (let [before (snapshot root)]
            (doseq [args [[] ["--only" "redefs"] ["--only" "resolve"]
                          ["--write"] ["--only" "redefs" "--write"]
                          ["--only" "resolve" "--write"] ["--only" "invalid"]]]
              (let [result (apply init! repo args)]
                (is (= (if (some #{"--write" "invalid"} args) 2 0) (:exit result)) (str result))
                (when (some #{"--write"} args)
                  (is (str/includes? (:err result) "Unknown option --write")))
                (is (= before (snapshot root))))))
          (finally (java.nio.file.Files/delete (.toPath (io/file repo "quality"))))))
      (adopt! root "--dirs" "src")
      (is (:ok? (r/check {:root root :ratchet :redefs})))
      (spit (io/file root "src/broken.clj") "(unclosed")
      (git! root "add" "src/broken.clj")
      (let [result (init! root)]
        (is (= 2 (:exit result)))
        (is (empty? (:out result)))
        (is (str/includes? (:err result) "src/broken.clj")))
      (is (false? (:ok? (r/check {:root root :ratchet :redefs})))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest check-rejects-missing-and-empty-scopes
  (with-fixture
    (fn [root]
      (spit (io/file root "limits.edn") "^{:dirs [\"scr\"]} {}")
      (git! root "add" "limits.edn")
      (doseq [kind [:redefs :dynamic-resolve]]
        (let [result (r/check {:root root :ratchet kind :data-file "limits.edn"})]
          (is (false? (:ok? result)))
          (is (str/includes? (str (:verdicts result)) "configured dir scr matched 0 indexed files")))
        (let [result (r/check {:root root :ratchet kind :data-file "limits.edn" :dirs ["dev" "scr"]})]
          (is (false? (:ok? result)))
          (is (str/includes? (str (:verdicts result)) "configured dir scr matched 0 indexed files")))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest metadata-and-alias-coverage
  (doseq [[kind sym] [[:redefs "with-redefs"] [:dynamic-resolve "resolve"]]]
    (let [count! #(r/count-uses (:symbols (r/kinds kind)) (str/replace % "USE" sym))]
      (is (= 2 (count! "^{:example USE :nested {:value clojure.core/USE}} f")))
      (is (= 1 (count! "^{:example USE} (f)")))
      (is (zero? (count! "(ns sample (:require [clojure.core :as core])) (core/USE)")))
      ;; Only the call's rename differs; declaration symbols still count.
      (is (= 3 (count! "(ns sample (:require [clojure.core :refer [USE] :rename {USE renamed}])) (USE)")))
      (is (= 2 (count! "(ns sample (:require [clojure.core :refer [USE] :rename {USE renamed}])) (renamed)"))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest scan-skips-symlink-directories
  (with-fixture
    (fn [root]
      (adopt! root)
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
            (is (str/ends-with? (first rows) "\tskipped_links\tuntracked\tskipped_submodules"))
            (is (str/ends-with? (second rows) "\t2\t0\t0")))
          (finally
            (doseq [[path _] links]
              (java.nio.file.Files/delete (.toPath (io/file root path))))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest index-ignores-symlinked-ancestors
  (with-fixture
    (fn [root]
      (with-fixture
        (fn [outside]
          (let [dir (io/file root "src/component")
                file (io/file dir "a.clj")]
            (.mkdir dir)
            (spit file "(with-redefs)")
            (git! root "add" "src/component")
            (git! root "-c" "commit.gpgsign=false" "-c" "user.name=t" "-c" "user.email=t@t" "commit" "-qm" "component")
            (io/delete-file file)
            (io/delete-file dir)
            (spit (io/file outside "a.clj") (str/join " " (repeat 5 "(with-redefs)")))
            (java.nio.file.Files/createSymbolicLink
             (.toPath dir) (.toPath outside) (make-array java.nio.file.attribute.FileAttribute 0))
            (try
              (is (= 1 (get (r/scan {:root root :symbols #{"with-redefs"}}) "src/component/a.clj")))
              (finally (java.nio.file.Files/delete (.toPath dir))))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest census-redacts-credentials
  (with-fixture
    (fn [root]
      (doseq [[url expected] [["https://user:SECRET123?#password@host/a?query#fragment" "https://host/a"]
                              ["https://x-access-token:SECRET123@github.com/a/b.git" "https://github.com/a/b.git"]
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
  (let [result (shell/sh (bin "ratchet-census"))]
    (is (= 2 (:exit result)))
    (is (empty? (:out result)))
    (is (str/includes? (:err result) "Usage: ratchet-census")))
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
      (git! root "add" "src/broken.clj")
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
      (git! root "add" "src/unicode.clj")
      (is (= 1 (get (r/scan {:root root :symbols #{"resolve"}}) "src/unicode.clj")))
      (spit (io/file root "missing.edn") "{}")
      (let [result (r/check {:root root :ratchet :redefs :data-file "missing.edn"})]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "data file not in the git index: missing.edn; git add it"))
        (is (nil? (:scanned-files result)))
        (is (str/starts-with? (first (r/report-lines :redefs result {:paths []}))
                              "ratchet redefs: ? files scanned;"))
        (is (= {} (:parse-errors result)))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
(deftest cli-is-bb-only
  (is (nil? (io/resource "kaocha_sublime/ratchet_cli.clj"))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest git-file-set
  (with-fixture
    (fn [root]
      (adopt! root)
      (spit (io/file root "src/new.clj") "(with-redefs)")
      (spit (io/file root ".gitignore") "src/ignored.clj\n")
      (spit (io/file root "src/ignored.clj") "(with-redefs)")
      (let [found (r/scan {:root root :symbols #{"with-redefs"}})]
        (is (nil? (get found "src/new.clj")))
        (is (nil? (get found "src/ignored.clj")))
        (is (not (contains? (meta found) :untracked)))
        (is (:ok? (r/check {:root root :ratchet :redefs}))))
      (let [result (shell/sh (bin "ratchet-census") (str root))]
        (is (zero? (:exit result)))
        (is (str/ends-with? (second (str/split-lines (:out result))) "\t0\t1\t0"))
        (is (str/includes? (:err result) "1 untracked Clojure files not counted: src/new.clj; git add")))
      (doseq [extension ["clj" "cljc" "cljs" "bb"]]
        (let [file (io/file root (str "nested/src/deep/a." extension))]
          (io/make-parents file)
          (spit file "(with-redefs)")))
      (git! root "add" "nested")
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
          (adopt! root)
          (git! root "-c" "protocol.file.allow=always" "submodule" "add" (str other) "sub")
          (let [result (shell/sh (bin "ratchet-census") (str root))
                rows (str/split-lines (:out result))]
            (is (zero? (:exit result)))
            (is (str/ends-with? (first rows) "\tskipped_submodules"))
            (is (str/ends-with? (second rows) "\t1")))
          (let [found (r/scan {:root root :symbols (:symbols (r/kinds :redefs))})]
            (is (= {"src/sample/core.cljc" 2 "test/sample/core_test.clj" 1} found))
            (is (= ["sub"] (:skipped-submodules (meta found))))
            (is (:ok? (r/check {:root root :ratchet :redefs})))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest git-scope-errors
  (doseq [[scope message typed args]
          [[:missing "configured dir scr matched 0 indexed files" "ratchet-init/missing-dir scr" ["--dirs" "scr"]]
           [:empty "matched 0 indexed Clojure files" "ratchet-init/empty-scan" []]
           [:plain "not a git repository" "ratchet-init/not-a-repo" []]]]
    (with-fixture
      (fn [root]
        (spit (io/file root "limits.edn") "{}")
        (git! root "add" "limits.edn")
        (case scope
          :empty (do (git! root "rm" "-r" "src" "test" "dev" "bb-src")
                     (.mkdir (io/file root "src"))
                     (spit (io/file root "src/untracked.clj") "(with-redefs)")
                     (spit (io/file root "README") "empty repo"))
          :plain (do
                   (doseq [file (reverse (file-seq (io/file root ".git")))]
                     (io/delete-file file true))
                   (is (not (zero? (:exit (shell/sh "git" "--no-replace-objects" "-c" "core.fsmonitor=false" "-C" (str root) "rev-parse" "--is-inside-work-tree" :env (r/git-env root)))))))
          nil)
        (spit (io/file root "limits.edn") "{}")
        (let [before (snapshot root)
              result (apply init! root args)]
          (is (= 2 (:exit result)) (str result))
          (is (str/includes? (:err result) typed))
          (is (= before (snapshot root))))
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
(deftest git-failures
  (with-fixture
    (fn [root]
      (spit (io/file root "limits.edn") "{}")
      (git! root "add" "limits.edn")
      (let [sh shell/sh]
        (doseq [failure [:missing "ls-files" "cat-file"]]
          (with-redefs [shell/sh (fn [& args]
                                  (cond
                                    (= :missing failure) (throw (java.io.IOException. "missing git"))
                                    (some #{failure} args) {:exit 1 :err "git broken"}
                                    :else (apply sh args)))]
            (let [result (r/check {:root root :ratchet :redefs :data-file "limits.edn"})]
              (is (false? (:ok? result)))
              (is (str/includes? (str (:verdicts result)) "git failed:"))))))
      ;; Deleted worktree files still have readable indexed blobs.
      (io/delete-file (io/file root "src/sample/core.cljc"))
      (is (= 2 (get (r/scan {:root root :symbols (:symbols (r/kinds :redefs))}) "src/sample/core.cljc")))
      (is (zero? (:exit (init! root)))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest unmerged-index-is-error
  (with-fixture
    (fn [root]
      (let [sha (str/trim (:out (git! root "rev-parse" ":src/sample/core.cljc")))]
        (git! root "update-index" "--index-info"
              :in (str "0 " (apply str (repeat 40 "0")) "\tsrc/sample/core.cljc\n"
                       "100644 " sha " 1\tsrc/sample/core.cljc\n"
                       "100644 " sha " 2\tsrc/sample/core.cljc\n"))
        (is (thrown-with-msg? clojure.lang.ExceptionInfo #"unmerged index entry"
                              (r/scan {:root root :symbols #{"with-redefs"}})))
        (is (= 2 (:exit (init! root))))
        (is (= 1 (:exit (shell/sh (bin "ratchet-census") (str root)))))))))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest git-environment-allowlist
  (is (= {"PATH" "/bin" "HOME" "/nonexistent/kaocha-sublime-ratchet-home" "GIT_CONFIG_NOSYSTEM" "1"
          "GIT_CONFIG_GLOBAL" "/dev/null" "GIT_NO_REPLACE_OBJECTS" "1"
          "GIT_NO_LAZY_FETCH" "1" "GIT_TERMINAL_PROMPT" "0"
          "GIT_OPTIONAL_LOCKS" "0" "LC_ALL" "C"}
         (r/git-env "/repo" {"PATH" "/bin" "GIT_TRACE" "trace" "GIT_DIR" "foreign"
                              "GIT_INDEX_FILE" "foreign" "GIT_EXEC_PATH" "foreign" "FOO" "bar"}))))


;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(defn check-fixture [root]
  (r/check {:root root :ratchet :redefs :data-file "limits.edn"}))

(defn empty-limits! [root]
  (spit (io/file root "limits.edn") "{}")
  (git! root "add" "limits.edn"))

(deftest replacement-objects-ignored
  (with-fixture
    (fn [root]
      (let [a (str/trim (:out (git! root "rev-parse" ":src/sample/core.cljc")))
            b (str/trim (:out (git! root "hash-object" "-w" "--stdin" :in "nil")))
            sh shell/sh
            calls (atom [])]
        (git! root "replace" a b)
        (with-redefs [shell/sh (fn [& args] (swap! calls conj args) (apply sh args))]
          (is (= 2 (get (r/scan {:root root :symbols (:symbols (r/kinds :redefs))})
                        "src/sample/core.cljc"))))
        (is (seq @calls))
        (doseq [args @calls]
          (is (some #{"--no-replace-objects"} args))
          (is (some #{["-c" "core.fsmonitor=false"]} (map vec (partition 2 1 args)))))))))

(deftest invalid-index-paths
  (with-fixture
    (fn [root]
      (empty-limits! root)
      (doseq [[octet content] [[128 "(with-redefs)"] [129 "nil"]]]
        (let [sha (str/trim (:out (git! root "hash-object" "-w" "--stdin" :in content)))
              record (byte-array (concat (.getBytes (str "100644 " sha "\tsrc/") "UTF-8")
                                         [(unchecked-byte octet)] (.getBytes ".clj" "UTF-8") [0]))]
          (git! root "update-index" "-z" "--index-info" :in (java.io.ByteArrayInputStream. record))))
      (let [result (check-fixture root)]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "path is not valid UTF-8: 7372632f802e636c6a"))))))

(deftest invalid-blob-utf8
  (with-fixture
    (fn [root]
      (empty-limits! root)
      (let [sha (str/trim (:out (git! root "hash-object" "-w" "--stdin"
                                     :in (java.io.ByteArrayInputStream. (byte-array [(unchecked-byte 128)])))))]
        (git! root "update-index" "--add" "--cacheinfo" "100644" sha "src/bad.clj"))
      (let [result (check-fixture root)]
        (is (false? (:ok? result)))
        (is (str/includes? (get (:parse-errors result) "src/bad.clj" "") "UTF-8"))))))

(deftest untracked-does-not-affect-check
  (with-fixture
    (fn [root]
      (adopt! root)
      (let [before (r/check {:root root :ratchet :redefs})]
        (spit (io/file root "src/new.clj") "(with-redefs)")
        (let [after (r/check {:root root :ratchet :redefs})]
          (is (= before after))
          (is (not (contains? after :untracked)))
          (is (not (contains? (meta (:found after)) :untracked))))))))

(deftest missing-index-blob
  (with-fixture
    (fn [root]
      (empty-limits! root)
      (git! root "update-index" "--add" "--cacheinfo" "100644"
            "1111111111111111111111111111111111111111" "src/missing.clj")
      (let [result (check-fixture root)]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "missing"))))))

(deftest large-index-blob
  (with-fixture
    (fn [root]
      (empty-limits! root)
      (spit (io/file root "src/large.clj") (String. (char-array (* 5 1024 1024) \space)))
      (git! root "add" "src/large.clj")
      (let [result (check-fixture root)]
        (is (false? (:ok? result)))
        (is (str/includes? (str (:verdicts result)) "blob too large (5242880 bytes): src/large.clj"))))))

(deftest dot-directory-scopes
  (with-fixture
    (fn [root]
      (spit (io/file root "build.clj") "(with-redefs)")
      (git! root "add" "build.clj")
      (is (= 1 (get (r/scan {:root root :dirs ["."] :symbols #{"with-redefs"}}) "build.clj")))
      (is (= (r/source-files {:root root :dirs ["src"]})
             (r/source-files {:root root :dirs ["./src"]})))
      (adopt! root "--dirs" ".")
      (is (:ok? (r/check {:root root :ratchet :redefs}))))))

(deftest snapshot-detects-empty-directory
  (with-fixture
    (fn [parent]
      (let [before (snapshot parent) dir (io/file parent "empty")]
        (is (= :dir (get before (str parent))))
        (.mkdir dir)
        (is (not= before (snapshot parent)))
        (is (= :dir (get (snapshot parent) (str dir))))))))


;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest report-bypasses-out-capture
  (with-fixture
    (fn [root]
      (adopt! root)
      (is (:ok? (r/check {:root root :ratchet :redefs})))
      (is (empty? (with-out-str (r/is-ratchet-green :redefs root)))))))

;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest report-line-shapes
  (is (= ["ratchet redefs: 0 files scanned; 0 symlinks and 0 submodules reported, not counted; 0 untracked files not counted until staged"]
         (r/report-lines :redefs {:scanned-files 0 :skipped-links [] :skipped-submodules []} {:paths []})))
  (is (= ["ratchet dynamic-resolve: 2 files scanned; 1 symlinks and 1 submodules reported, not counted; 1 untracked files not counted until staged"
          "ratchet dynamic-resolve: symlink reported, not counted: src/link.clj"
          "ratchet dynamic-resolve: submodule reported, not counted: sub"
          "ratchet dynamic-resolve: untracked, not counted until staged: src/new.clj"]
         (r/report-lines :dynamic-resolve
                         {:scanned-files 2 :skipped-links ["src/link.clj"] :skipped-submodules ["sub"]}
                         {:paths ["src/new.clj"]})))
  (is (= ["ratchet redefs: 0 files scanned; 0 symlinks and 0 submodules reported, not counted; 0 untracked files not counted until staged"
          "ratchet redefs: untracked listing unavailable: git broken"]
         (r/report-lines :redefs {:scanned-files 0 :skipped-links [] :skipped-submodules []} {:error "git broken"})))
  (testing "a missing count is shown as unknown, never as 0"
    (is (str/starts-with? (first (r/report-lines :redefs {} {:paths []}))
                          "ratchet redefs: ? files scanned;"))))

;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest visible-advisories-preserve-verdict
  (with-fixture
    (fn [root]
      (with-fixture
        (fn [other]
          (adopt! root)
          (java.nio.file.Files/createSymbolicLink
           (.toPath (io/file root "src/link.clj"))
           (.toPath (io/file "sample/core.cljc"))
           (make-array java.nio.file.attribute.FileAttribute 0))
          (git! root "add" "src/link.clj")
          (git! root "-c" "protocol.file.allow=always" "submodule" "add" (str other) "sub")
          (spit (io/file root "src/new.clj") "(with-redefs)")
          (let [result (r/check {:root root :ratchet :redefs})
                counters (ref t/*initial-report-counters*)
                output (let [bytes (java.io.ByteArrayOutputStream.)]
                         (with-open [stream (java.io.PrintStream. bytes true "UTF-8")]
                           (binding [t/*report-counters* counters
                                     r/*report-out* stream]
                             (r/is-ratchet-green :redefs root)))
                         (.toString bytes "UTF-8"))
                lines ["ratchet redefs: 4 files scanned; 1 symlinks and 1 submodules reported, not counted; 1 untracked files not counted until staged"
                       "ratchet redefs: symlink reported, not counted: src/link.clj"
                       "ratchet redefs: submodule reported, not counted: sub"
                       "ratchet redefs: untracked, not counted until staged: src/new.clj"]]
            (is (:ok? result))
            (is (= 4 (:scanned-files result)))
            (is (= ["src/link.clj"] (:skipped-links result)))
            (is (= ["sub"] (:skipped-submodules result)))
            (is (= {:paths ["src/new.clj"]} (r/untracked-advisory root nil)))
            (is (= lines (str/split-lines output)))
            (is (= {:test 0 :pass 1 :fail 0 :error 0} @counters))
            (let [init (init! root "--only" "redefs")]
              (is (zero? (:exit init)))
              (is (str/includes? (:err init) (first lines))))))))))

;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest advisory-uses-configured-dirs
  (with-fixture
    (fn [root]
      (adopt! root)
      (io/make-parents (io/file root "lib/core.clj"))
      (spit (io/file root "lib/core.clj") "(ns lib.core)")
      (spit (io/file root (:data-file (r/kinds :redefs))) "^{:dirs [\"lib\"]} {}")
      (git! root "add" "lib/core.clj" "quality")
      (spit (io/file root "lib/new.clj") "(with-redefs)")
      (let [result (r/check {:root root :ratchet :redefs})
            counters (ref t/*initial-report-counters*)
            output (let [bytes (java.io.ByteArrayOutputStream.)]
                     (with-open [stream (java.io.PrintStream. bytes true "UTF-8")]
                       (binding [t/*report-counters* counters
                                 r/*report-out* stream]
                         (r/is-ratchet-green :redefs root)))
                     (.toString bytes "UTF-8"))]
        (is (= ["lib"] (:dirs result)))
        (is (str/includes? output "ratchet redefs: untracked, not counted until staged: lib/new.clj"))
        (is (= {:test 0 :pass 1 :fail 0 :error 0} @counters) "the advisory never changes the verdict")))))

;; INTENT-TEST: RATCHET-INDEX-INPUTS-062
(deftest untracked-advisory-failure
  (with-fixture
    (fn [root]
      (adopt! root)
      (let [sh shell/sh
            calls (atom 0)
            counters (ref t/*initial-report-counters*)]
        (with-redefs [shell/sh (fn [& args]
                                (if (some #{"--others"} args)
                                  (do (swap! calls inc) {:exit 1 :err "listing broken"})
                                  (apply sh args)))]
          (is (:ok? (r/check {:root root :ratchet :redefs})))
          (is (zero? @calls))
          (is (= {:error "git failed: listing broken"} (r/untracked-advisory root nil)))
          (is (str/includes? (let [bytes (java.io.ByteArrayOutputStream.)]
                               (with-open [stream (java.io.PrintStream. bytes true "UTF-8")]
                                 (binding [t/*report-counters* counters
                                           r/*report-out* stream]
                                   (r/is-ratchet-green :redefs root)))
                               (.toString bytes "UTF-8"))
                             "ratchet redefs: untracked listing unavailable: git failed: listing broken"))
          (is (= {:test 0 :pass 1 :fail 0 :error 0} @counters)))))))
