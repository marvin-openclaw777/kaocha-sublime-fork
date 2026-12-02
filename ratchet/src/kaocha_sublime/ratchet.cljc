(ns kaocha-sublime.ratchet
  "Exact source budgets, shared by JVM tests and Babashka tools. Never loads scanned code."
  #?(:clj (:require [clojure.edn :as edn]
            [clojure.java.io :as io]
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

(defn source-files
  "Sorted relative path -> File. Exclusions are exact forward-slash relative paths."
  [{:keys [root dirs exclude] :or {root "." dirs default-dirs}}]
  (let [base (.toPath (.getCanonicalFile (io/file root)))
        excluded (set exclude)]
    (into (sorted-map)
          (for [dir dirs
                :let [d (io/file root dir)] :when (.isDirectory d)
                f (tree-seq #(and (.isDirectory %)
                                 (not (java.nio.file.Files/isSymbolicLink (.toPath %))))
                            #(seq (.listFiles %)) d)
                :when (and (.isFile f) (re-find #"\.(clj|cljc|cljs|bb)$" (.getName f)))
                :let [path (str/replace (str (.relativize base (.toPath (.getCanonicalFile f)))) "\\" "/")]
                :when (not (contains? excluded path))]
            [path f]))))

(defn scan
  "Sorted {relative-path positive-count}, with :parse-errors {path message} metadata.
  Errors are evidence, never zero counts; check and CLI make them failures."
  [{:keys [symbols] :as opts}]
  (let [files (source-files opts)
        {:keys [found errors]}
        (reduce (fn [acc [path file]]
                  (try
                    (let [n (count-uses symbols (slurp file :encoding "UTF-8"))]
                      (cond-> acc (pos? n) (assoc-in [:found path] n)))
                    (catch Exception ex (assoc-in acc [:errors path] (ex-message ex)))
                    (catch StackOverflowError _ (assoc-in acc [:errors path] "reader stack overflow"))))
                {:found (sorted-map) :errors (sorted-map)} files)]
    (with-meta found {:parse-errors errors :scanned-files (count files)})))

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
          failures (vec (concat
                         (verdicts ratchet limits found)
                         (for [[p message] errors] (str p ": parse error: " message))
                         (for [dir (:dirs scan-opts)
                               :when (not (.isDirectory (io/file root dir)))]
                           (str "configured scan directory does not exist: " (io/file root dir)))
                         (when (zero? (:scanned-files (meta found)))
                           [(str "scanned 0 files under " root "; check :root and :dirs")])))]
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
