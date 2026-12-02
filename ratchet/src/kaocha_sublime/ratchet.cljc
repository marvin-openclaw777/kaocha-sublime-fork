(ns kaocha-sublime.ratchet
  "Exact source budgets, shared by JVM tests and Babashka tools. Never loads scanned code."
  #?(:clj (:require [clojure.edn :as edn]
            [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :as t]
            [edamame.core :as e])))

#?(:clj
   (do

(def default-dirs ["src" "test" "dev" "bb-src"])
(def kinds
  {:redefs {:symbols #{"with-redefs" "with-redefs-fn" "alter-var-root"}
            :data-file "quality/with-redefs/baseline.edn"}
   :dynamic-resolve {:symbols #{"requiring-resolve" "ns-resolve" "resolve"}
                     :data-file "quality/requiring-resolve/allowlist.edn"}})

(defn parse-source [text]
  (e/parse-string-all text {:all true :read-cond :preserve
                          :auto-resolve (fn [alias] (if (= :current alias) 'user alias))
                          :readers (fn [_] identity)}))

;; INTENT: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(defn count-uses
  "Count bare or clojure.core symbols, including metadata and all reader branches."
  [symbol-names text]
  (let [names (set (map name symbol-names))]
    (count (filter #(and (symbol? %) (contains? names (name %))
                        (contains? #{nil "clojure.core"} (namespace %)))
                   (tree-seq #(or (coll? %) (reader-conditional? %) (seq (meta %)))
                             #(concat (cond
                                        (reader-conditional? %) (:form %)
                                        (coll? %) (seq %))
                                      (when-let [m (meta %)] [m]))
                             (parse-source text))))))

(defn- git-command [root & args]
  (try
    (apply shell/sh "git" "-C" (str root) args)
    (catch Exception ex
      (throw (ex-info (str "git ls-files failed: " (ex-message ex))
                      {:type :ratchet-init/git-failed} ex)))))

(defn- git-files [root & args]
  (let [{:keys [exit out err]} (apply git-command root "ls-files" args)]
    (when-not (zero? exit)
      (throw (ex-info (str "git ls-files failed: " (str/trim err))
                      {:type :ratchet-init/git-failed})))
    (remove str/blank? (str/split out #"\u0000"))))

(defn source-files
  "Git-listed regular files, sorted and relative to root; never walks directories.
  Metadata reports skipped links/gitlinks and unreadable listed paths."
  [{:keys [root dirs exclude] :or {root "."} :as opts}]
  (let [dirs (or dirs default-dirs)
        {:keys [exit out]} (git-command root "rev-parse" "--is-inside-work-tree")
        _ (when-not (and (zero? exit) (= "true" (str/trim out)))
            (throw (ex-info (str "not a git repository: " root) {:type :ratchet-init/not-a-repo})))
        ;; Index modes expose directory links and gitlinks that extension globs
        ;; cannot match. This inventory never opens their targets.
        entries (git-files root "--stage" "-z" "--" ".")
        submodules (into (sorted-set)
                         (keep #(when (str/starts-with? % "160000 ")
                                  (second (str/split % #"\t" 2)))) entries)
        index-links (keep #(when (str/starts-with? % "120000 ")
                             (second (str/split % #"\t" 2))) entries)
        pathspecs (for [dir dirs extension ["clj" "cljc" "cljs" "bb"]]
                    (str ":(glob)" (str/replace dir #"/$" "") "/**/*." extension))
        paths (if (seq pathspecs)
                (set (apply git-files root "-z" "--cached" "--others" "--exclude-standard" "--" pathspecs))
                #{})
        link? #(java.nio.file.Files/isSymbolicLink (.toPath (io/file root %)))
        links (into (sorted-set) (filter link?) (concat paths index-links))
        candidates (remove #(or (contains? links %) (contains? submodules %)
                                (contains? (set exclude) %)) paths)
        nofollow (into-array java.nio.file.LinkOption [java.nio.file.LinkOption/NOFOLLOW_LINKS])
        files (into (sorted-map)
                    (for [path candidates
                          :let [file (io/file root path)]
                          :when (java.nio.file.Files/isRegularFile (.toPath file) nofollow)]
                      [path file]))
        errors (into (sorted-map)
                     (for [path candidates :when (not (contains? files path))]
                       [path "listed path is not a readable regular file"]))
        _ (when (contains? opts :dirs)
            (doseq [dir dirs
                    :let [prefix (str (str/replace dir #"/$" "") "/")]
                    :when (not-any? #(str/starts-with? % prefix) candidates)]
              (throw (ex-info (str "configured dir " dir " matched 0 files")
                              {:type :ratchet-init/missing-dir :dir dir}))))
        _ (when (empty? candidates)
            (throw (ex-info (str "matched 0 Clojure files under " root " for dirs " dirs
                                 "; check :root and :dirs")
                            {:type :ratchet-init/empty-scan})))]
    (with-meta files {:skipped-links (vec links) :skipped-submodules (vec submodules)
                      :parse-errors errors})))

(defn scan
  "Sorted {relative-path positive-count}, with parse errors and skip metadata.
  Scope errors throw; check and CLI make every error a failure."
  [{:keys [symbols] :as opts}]
  (let [files (source-files opts)
        {:keys [found errors]}
        (reduce (fn [acc [path file]]
                  (try
                    (let [n (count-uses symbols (slurp file :encoding "UTF-8"))]
                      (cond-> acc (pos? n) (assoc-in [:found path] n)))
                    (catch Exception ex (assoc-in acc [:errors path] (ex-message ex)))
                    (catch StackOverflowError _ (assoc-in acc [:errors path] "reader stack overflow"))))
                {:found (sorted-map) :errors (:parse-errors (meta files))} files)]
    (with-meta found (assoc (meta files) :parse-errors errors :scanned-files (count files)))))

(defn verdicts
  "Failure strings for exact counts and required dynamic-resolve reasons."
  [kind limits found]
  (let [normalized (into (sorted-map) (map (fn [[p v]] [p (if (map? v) v {:max v})])) limits)
        data-file (:data-file (kinds kind))]
    (vec
     (concat
      (for [[path {:keys [max reason]}] normalized
            :when (or (not (and (integer? max) (<= 0 max)))
                      (and (= kind :dynamic-resolve)
                           (or (not (string? reason)) (str/blank? reason))))]
        (str path ": invalid limit; needs a nonnegative :max"
             (when (= kind :dynamic-resolve) " and non-blank :reason")))
      (for [[path n] found
            :let [limit (get-in normalized [path :max])]
            :when (or (nil? limit) (and (number? limit) (> n limit)))]
        (str path ": " n " uses; " (if (nil? limit) "file not on the baseline/allowlist" (str "limit is " limit))
             (if (= kind :redefs) ". Pass a stub implementation through an io/<effect>/interface instead."
                 ". Use a top-level (:require ...); exceptions need a reason in quality/requiring-resolve/allowlist.edn.")))
      (for [[path {:keys [max]}] normalized
            :let [n (get found path 0)] :when (and (number? max) (< n max))]
        (str path ": now " n " uses, baseline/allowlist still says " max
             ". Lower it to " n " in " data-file
             (when (zero? n) " (or remove the entry)") " to lock the gain in."))))))

(defn check
  "Check :ratchet (:redefs or :dynamic-resolve) under :root.
  Optional :data-file, :dirs, :exclude override defaults and data-map metadata."
  [{:keys [root ratchet data-file] :or {root "."} :as opts}]
  (try
    (let [config (or (kinds ratchet) (throw (ex-info "Unknown ratchet" {:ratchet ratchet})))
          limits (edn/read-string (slurp (io/file root (or data-file (:data-file config))) :encoding "UTF-8"))
          _ (when-not (map? limits) (throw (ex-info "Ratchet data must be a map" {})))
          scan-opts (merge {:root root :symbols (:symbols config)}
                           (select-keys (meta limits) [:dirs :exclude])
                           (select-keys opts [:dirs :exclude]))
          found (scan scan-opts)
          errors (:parse-errors (meta found))
          failures (vec (concat (verdicts ratchet limits found)
                                (for [[p message] errors] (str p ": parse error: " message))))]
      {:ok? (empty? failures) :found found :verdicts failures :parse-errors errors})
    (catch Exception ex
      {:ok? false :found (sorted-map) :parse-errors {}
       :verdicts [(str "ratchet/config: " (ex-message ex))]})))

(defn is-ratchet-green
  "clojure.test helper: one assertion with every failure's file and repair guidance."
  [kind root]
  (let [result (check {:root root :ratchet kind})]
    (t/is (:ok? result) (str/join "\n" (:verdicts result)))))
))
