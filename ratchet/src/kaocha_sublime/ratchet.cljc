(ns kaocha-sublime.ratchet
  "Exact source budgets, shared by JVM tests and Babashka tools. Never loads scanned code."
  #?(:clj (:require [clojure.edn :as edn]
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

;; INTENT: RATCHET-INDEX-INPUTS-062
(defn git-env
  "Closed child environment; PATH is the only inherited value."
  ([root] (git-env root (System/getenv)))
  ([_root env]
   ;; Git < 2.32 ignores GIT_CONFIG_GLOBAL and reads $HOME/.gitconfig.
   ;; HOME at the worktree reads worktree config; a nonexistent HOME reads
   ;; nothing and, unlike a temp dir, writes nothing (init is print-only).
   {"PATH" (get env "PATH") "HOME" "/nonexistent/kaocha-sublime-ratchet-home" "GIT_CONFIG_NOSYSTEM" "1"
    "GIT_CONFIG_GLOBAL" "/dev/null" "GIT_NO_REPLACE_OBJECTS" "1"
    "GIT_NO_LAZY_FETCH" "1" "GIT_TERMINAL_PROMPT" "0"
    "GIT_OPTIONAL_LOCKS" "0" "LC_ALL" "C"}))

(defn git-argv [root]
  ["git" "--no-replace-objects" "-c" "core.fsmonitor=false" "-C" (str root)])

(defn git-command [root & args]
  (try
    (apply shell/sh (concat (git-argv root) args [:env (git-env root)]))
    (catch Exception ex
      (throw (ex-info (str "git failed: " (ex-message ex))
                      {:type :ratchet-init/git-failed} ex)))))

;; INTENT: RATCHET-GIT-REASONS-063
(defn redact-userinfo [url]
  (-> url
      (str/replace #"^((?:[A-Za-z][A-Za-z0-9+.-]*:)?//)[^/]*@" "$1")
      (str/replace #"[?#].*$" "")))

;; INTENT: RATCHET-GIT-REASONS-063
(defn git-reason [err]
  (let [reason (-> (str/trim err)
                   (str/replace #"[\r\n\t]+" " ")
                   (str/replace #"(?:[A-Za-z][A-Za-z0-9+.-]*:)?//[^\s\"'<>]+"
                                redact-userinfo))]
    (subs reason 0 (min 500 (count reason)))))

;; INTENT: RATCHET-GIT-REASONS-063
(defn- git-output [root & args]
  (let [{:keys [exit out err]} (apply git-command root args)]
    (when-not (zero? exit)
      (throw (ex-info (str "git failed: " (git-reason err))
                      {:type :ratchet-init/git-failed})))
    out))

;; INTENT: RATCHET-GIT-REASONS-063
(defn- repository! [root]
  (let [{:keys [exit out err]} (git-command root "rev-parse" "--is-inside-work-tree")]
    (when-not (and (zero? exit) (= "true" (str/trim out)))
      (throw (ex-info (str "not a git repository: " root
                           (when-not (str/blank? err) (str ": " (git-reason err)))) {:type :ratchet-init/not-a-repo})))))

(defn- strict-utf8 [bytes]
  (str (.decode (doto (.newDecoder java.nio.charset.StandardCharsets/UTF_8)
                  (.onMalformedInput java.nio.charset.CodingErrorAction/REPORT)
                  (.onUnmappableCharacter java.nio.charset.CodingErrorAction/REPORT))
                (java.nio.ByteBuffer/wrap bytes))))

(defn- git-files [root & args]
  (let [bytes (apply git-output root "ls-files" (concat args [:out-enc :bytes]))]
    (loop [start 0 end 0 entries []]
      (if (= end (alength bytes))
        entries
        (if (zero? (aget bytes end))
          (let [entry (java.util.Arrays/copyOfRange bytes start end)
                path-start (if (some #{"-s"} args)
                             (inc (or (first (keep-indexed #(when (= 9 %2) %1) entry)) -1)) 0)
                path (java.util.Arrays/copyOfRange entry path-start (alength entry))]
            (recur (inc end) (inc end)
                   (conj entries (try (strict-utf8 entry)
                                      (catch java.nio.charset.CharacterCodingException _
                                        (throw (ex-info
                                                (str "path is not valid UTF-8: "
                                                     (apply str (map #(format "%02x" (bit-and 255 %)) path))) {})))))))
          (recur start (inc end) entries))))))

(defn- index-entries [root pathspecs]
  (for [entry (apply git-files root "-s" "-z" "--" pathspecs)
        :let [[header path] (str/split entry #"\t" 2)
              [mode sha stage] (str/split header #" ")]]
    (do
      (when-not (= "0" stage)
        (throw (ex-info (str "unmerged index entry: " path) {:type :ratchet-init/unmerged})))
      {:mode mode :sha sha :path path})))

(defn- blobs [root entries]
  (if (empty? entries)
    (sorted-map)
    (try
      ;; Check sizes before requesting any bodies, including missing objects.
      (let [headers (str/split-lines
                     (git-output root "cat-file" "--batch-check"
                                 :in (str (str/join "\n" (map :sha entries)) "\n")))
            _ (doseq [[{:keys [path sha]} header] (map vector entries headers)]
                (let [[actual kind size] (str/split header #" ")]
                  (when-not (and (= actual sha) (= kind "blob") size)
                    (throw (ex-info (str "invalid blob response for " path ": " header) {})))
                  (when (> (Long/parseLong size) (* 4 1024 1024))
                    (throw (ex-info (str "blob too large (" size " bytes): " path) {})))))
            builder (ProcessBuilder. ^java.util.List (conj (git-argv root) "cat-file" "--batch"))
            env (.environment builder)
            _ (.clear env)
            _ (.putAll env (git-env root))
            process (.start (.redirectError builder java.lang.ProcessBuilder$Redirect/INHERIT))]
        (try
          (with-open [in (java.io.DataInputStream. (.getInputStream process))
                      out (java.io.OutputStreamWriter. (.getOutputStream process) "UTF-8")]
            (let [result
                  (into (sorted-map)
                        (for [{:keys [path sha]} entries]
                          (do
                            (.write out (str sha "\n"))
                            (.flush out)
                            (let [[actual kind size :as header] (str/split (or (.readLine in) "") #" ")]
                              (when-not (and (= actual sha) (= kind "blob") size)
                                (throw (ex-info (str "invalid blob response for " path ": " header) {})))
                              (when (> (Long/parseLong size) (* 4 1024 1024))
                                (throw (ex-info (str "blob too large (" size " bytes): " path) {})))
                              (let [bytes (byte-array (Integer/parseInt size))]
                                (.readFully in bytes)
                                (when-not (= 10 (.read in))
                                  (throw (ex-info "invalid blob delimiter" {})))
                                [path (try (strict-utf8 bytes)
                                           (catch java.nio.charset.CharacterCodingException _
                                             (ex-info "blob content is not valid UTF-8" {})))])))))]
              (.close out)
              (when-not (zero? (.waitFor process))
                (throw (ex-info "cat-file exited unsuccessfully" {})))
              result))
          (finally (.destroy process))))
      (catch Exception ex
        (throw (ex-info (str "git failed: cat-file: " (ex-message ex))
                        {:type :ratchet-init/git-failed} ex))))))

(defn- indexed-data [root path]
  (repository! root)
  (let [entries (filter #(and (= path (:path %)) (#{"100644" "100755"} (:mode %)))
                        (index-entries root [(str ":(literal)" path)]))]
    (when (empty? entries)
      (throw (ex-info (str "data file not in the git index: " path "; git add it")
                      {:type :ratchet-init/data-not-indexed})))
    (let [value (get (blobs root entries) path)]
      (if (instance? Exception value) (throw value) value))))

(defn- dir-prefix [dir]
  (let [dir (-> dir (str/replace #"^(\./)+" "") (str/replace #"/+$" ""))]
    (if (#{"" "."} dir) "" (str dir "/"))))

(defn- source-pathspecs [dirs]
  (for [dir dirs extension ["clj" "cljc" "cljs" "bb"]]
    (str ":(glob)" (dir-prefix dir) "**/*." extension)))

(defn untracked-advisory [root dirs]
  (try
    {:paths (vec (sort (apply git-files root "-z" "--others" "--exclude-standard" "--"
                              (source-pathspecs (or dirs default-dirs)))))}
    (catch Exception ex {:error (ex-message ex)})))

;; INTENT: RATCHET-INDEX-INPUTS-062
(defn report-lines [kind result untracked]
  (let [prefix (str "ratchet " (name kind) ": ")
        {:keys [scanned-files skipped-links skipped-submodules]} result
        {:keys [paths error]} untracked]
    (vec (concat
          [(str prefix (if (some? scanned-files) scanned-files "?") " files scanned; "
                (count skipped-links) " symlinks and " (count skipped-submodules)
                " submodules reported, not counted; " (count paths)
                " untracked files not counted until staged")]
          (map #(str prefix "symlink reported, not counted: " %) skipped-links)
          (map #(str prefix "submodule reported, not counted: " %) skipped-submodules)
          (map #(str prefix "untracked, not counted until staged: " %) paths)
          (when error [(str prefix "untracked listing unavailable: " error)])))))

(defn source-files
  "Sorted {relative-path UTF-8-index-contents}; never opens worktree paths.
  Metadata reports repo-wide links/gitlinks."
  [{:keys [root dirs exclude] :or {root "."} :as opts}]
  (repository! root)
  (let [dirs (or dirs default-dirs)
        entries (index-entries root ["."])
        skipped (fn [mode] (vec (sort (map :path (filter #(= mode (:mode %)) entries)))))
        pathspecs (source-pathspecs dirs)
        selected (when (seq pathspecs) (index-entries root pathspecs))
        candidates (filter #(and (#{"100644" "100755"} (:mode %))
                                 (not (contains? (set exclude) (:path %)))) selected)]
    (when (contains? opts :dirs)
      (doseq [dir dirs
              :let [prefix (dir-prefix dir)]
              :when (not-any? #(str/starts-with? (:path %) prefix) candidates)]
        (throw (ex-info (str "configured dir " dir " matched 0 indexed files")
                        {:type :ratchet-init/missing-dir :dir dir}))))
    (when (empty? candidates)
      (throw (ex-info (str "matched 0 indexed Clojure files under " root " for dirs " dirs
                           "; check :root and :dirs")
                      {:type :ratchet-init/empty-scan})))
    (with-meta (blobs root candidates)
      {:skipped-links (skipped "120000") :skipped-submodules (skipped "160000")
       :parse-errors {}})))

(defn scan
  "Sorted {relative-path positive-count}, with parse errors and skip metadata.
  Scope errors throw; check and CLI make every error a failure."
  [{:keys [symbols sources] :as opts}]
  (let [files (or sources (source-files opts))
        {:keys [found errors]}
        (reduce (fn [acc [path text]]
                  (try
                    (let [_ (when (instance? Exception text) (throw text))
                          n (count-uses symbols text)]
                      (cond-> acc (pos? n) (assoc-in [:found path] n)))
                    (catch Exception ex (assoc-in acc [:errors path] (ex-message ex)))
                    (catch StackOverflowError _ (assoc-in acc [:errors path] "reader stack overflow"))))
                {:found (sorted-map) :errors {}} files)]
    (with-meta found (assoc (meta files) :parse-errors errors :scanned-files (count files)))))

(defn verdicts
  "Failure strings for exact counts and required dynamic-resolve reasons."
  [kind limits found]
  (let [normalized (into (sorted-map) (map (fn [[p v]] [p (if (map? v) v {:max v})])) limits)
        data-file (:data-file (kinds kind))]
    (vec
     (concat
      (for [[path {:keys [max reason] entry-kind :kind}] normalized
            :when (or (not (and (integer? max) (<= 0 max)))
                      (and (= kind :dynamic-resolve)
                           (or (not (string? reason)) (str/blank? reason)
                               (and (= entry-kind :boundary)
                                    (str/starts-with? reason "baselined ")
                                    (str/includes? reason "by ratchet-init")))))]
        (str path ": invalid limit; needs a nonnegative :max"
             (when (= kind :dynamic-resolve) " and non-blank :reason (boundary reasons cannot be ratchet-init placeholders)")))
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
          limits (edn/read-string (indexed-data root (or data-file (:data-file config))))
          _ (when-not (map? limits) (throw (ex-info "Ratchet data must be a map" {})))
          scan-opts (merge {:root root :symbols (:symbols config)}
                           (select-keys (meta limits) [:dirs :exclude])
                           (select-keys opts [:dirs :exclude]))
          found (scan scan-opts)
          errors (:parse-errors (meta found))
          failures (vec (concat (verdicts ratchet limits found)
                                (for [[p message] errors] (str p ": parse error: " message))))]
      (merge {:ok? (empty? failures) :found found :verdicts failures :parse-errors errors
              :dirs (or (:dirs scan-opts) default-dirs)}
             (select-keys (meta found) [:scanned-files :skipped-links :skipped-submodules])))
    (catch Exception ex
      {:ok? false :scanned-files 0 :skipped-links [] :skipped-submodules [] :found (sorted-map) :parse-errors {}
       :verdicts [(str "ratchet/config: " (ex-message ex))]})))

(defn is-ratchet-green
  "clojure.test helper: print advisory scope, then assert the index-only verdict."
  [kind root]
  (let [result (check {:root root :ratchet kind})
        untracked (if (:dirs result)
                    (untracked-advisory root (:dirs result))
                    {:error "scan scope unknown (ratchet config error)"})]
    (doseq [line (report-lines kind result untracked)] (println line))
    (t/is (:ok? result) (str/join "\n" (:verdicts result)))))
))
