(ns kaocha-sublime.ratchet-cli
  "Babashka-only, print-only initialization and census."
  (:require [clojure.pprint :as pp]
            [clojure.string :as str]
            [kaocha-sublime.ratchet :as r]))

(defn inventory [root dirs]
  (let [sources (r/source-files (cond-> {:root root} (some? dirs) (assoc :dirs dirs)))
        scan! #(r/scan {:sources sources :symbols (:symbols (r/kinds %))})
        redefs (scan! :redefs)
        resolves (scan! :dynamic-resolve)
        errors (merge (:parse-errors (meta redefs)) (:parse-errors (meta resolves)))
        advisory (r/untracked-advisory root dirs)]
    ^{:untracked-advisory advisory}
    {:repo (last (str/split (str/replace (str root) #"/+$" "") #"/"))
     :sources sources
     :redef_files (count redefs) :redef_uses (reduce + 0 (vals redefs))
     :resolve_files (count resolves) :resolve_uses (reduce + 0 (vals resolves))
     :redefs redefs :dynamic_resolve resolves
     :skipped_links (count (:skipped-links (meta redefs)))
     :skipped_submodules (:skipped-submodules (meta redefs))
     :untracked (or (:paths advisory) [])
     :parse_errors (count errors) :parse_error_files errors}))

(defn namespaces [sources]
  (into (sorted-map)
        (for [[path text] sources
              form (r/parse-source text)
              :when (and (seq? form) (= 'ns (first form)) (symbol? (second form)))]
          [path (second form)])))

(defn test-text [names repo]
  (let [chosen (or (first (filter #(str/includes? % ".") (map str (vals names))))
                   (some-> names vals first str) (str/replace repo #"[^A-Za-z0-9_-]" "-"))
        prefix (first (str/split chosen #"\."))
        prefix (if (re-find #"^[A-Za-z_]" prefix) prefix (str "repo-" prefix))]
    (str "(ns " prefix ".ratchets-test\n"
         "  (:require [clojure.test :refer [deftest]] [kaocha-sublime.ratchet :as r]))\n"
         "(deftest with-redefs-never-grow (r/is-ratchet-green :redefs \".\"))\n"
         "(deftest dynamic-resolve-only-on-allowlist (r/is-ratchet-green :dynamic-resolve \".\"))\n")))

(def alias-text
  ":ratchets {:extra-deps {io.github.realgenekim/kaocha-sublime-ratchet {:git/url \"https://github.com/realgenekim/kaocha-sublime\" :git/sha \"<sha>\" :deps/root \"ratchet\"}} :extra-paths [\"test\"]}")

(defn options [args]
  (loop [args args opts {}]
    (if-let [arg (first args)]
      (if (#{"--root" "--dirs" "--only"} arg)
        (let [v (second args)]
          (when (or (nil? v) (str/starts-with? v "--"))
            (throw (ex-info (str "Missing value for " arg) {:type :ratchet-init/usage})))
          (when (and (= arg "--only") (not (#{"redefs" "resolve"} v)))
            (throw (ex-info "--only must be redefs or resolve" {:type :ratchet-init/usage})))
          (recur (nnext args) (assoc opts (keyword (subs arg 2)) (if (= arg "--dirs") (str/split v #",") v))))
        (throw (ex-info (str "Unknown option " arg) {:type :ratchet-init/usage})))
      (do (when-not (:root opts)
            (throw (ex-info "--root is required" {:type :ratchet-init/usage})))
          opts))))

(defn report-untracked [report]
  (when (seq (:untracked report))
    (binding [*out* *err*]
      (println (str "advisory: " (count (:untracked report)) " untracked Clojure files not counted: "
                    (str/join ", " (:untracked report)) "; git add them to put them under the ratchet")))))

(defn init-main [args]
  (try
    (let [{:keys [root dirs only]} (options args)
          report (inventory root dirs)]
      (report-untracked report)
      (binding [*out* *err*]
        (doseq [[choice kind] [["redefs" :redefs] ["resolve" :dynamic-resolve]]
                :when (or (nil? only) (= only choice))]
          (let [lines (r/report-lines kind
                                      (assoc (meta (:sources report))
                                             :scanned-files (count (:sources report)))
                                      (:untracked-advisory (meta report)))]
            (println (first lines))
            (doseq [line lines :when (str/includes? line "untracked listing unavailable")]
              (println line))))
        (println (str "repo=" (:repo report) " redef_files=" (:redef_files report)
                      " redef_uses=" (:redef_uses report) " resolve_files=" (:resolve_files report)
                      " resolve_uses=" (:resolve_uses report))))
      (if (pos? (:parse_errors report))
        (do (doseq [[p message] (:parse_error_files report)]
              (binding [*out* *err*] (println "ratchet-init/parse-error" p message)))
            2)
        (let [names (namespaces (:sources report))
              reason (str "baselined by ratchet-init " (java.time.LocalDate/now java.time.ZoneOffset/UTC)
                          "; replace with a real reason or remove")
              limits (into (sorted-map) (map (fn [[p n]] [p {:max n :kind :debt :reason reason}]))
                           (:dynamic_resolve report))]
          (doseq [[choice kind data] [["redefs" :redefs (:redefs report)]
                                      ["resolve" :dynamic-resolve limits]]
                  :when (or (nil? only) (= only choice))]
            (println (str ";; ==== " (:data-file (r/kinds kind)) " ===="))
            (when dirs (println (str "^{:dirs " (pr-str dirs) "}")))
            (pp/pprint data))
          (binding [*out* *err*]
            (println "Add consumer test namespace:")
            (print (test-text names (:repo report)))
            (println "Add deps alias:" alias-text)
            (println "Add to .clj-kondo/config.edn:")
            (pp/pprint
             {:config-in-ns
              (into (sorted-map)
                    (for [path (keys (:dynamic_resolve report)) :let [n (get names path)] :when n]
                      [n {:linters {:discouraged-var {:level :off}}}]))}))
          0)))
    (catch Exception ex
      (binding [*out* *err*] (println (or (:type (ex-data ex)) :ratchet-init/error)
                                     (or (:dir (ex-data ex)) "") (ex-message ex)))
      2)))

(defn git-value [root & args]
  (try
    (let [{:keys [exit out]} (apply r/git-command root args)]
      (if (zero? exit) (str/trim out) "-"))
    (catch Exception _ "-")))

;; INTENT: RATCHET-GIT-REASONS-063
(defn tsv-field [value]
  (-> (str value)
      (str/replace "\\" "\\\\")
      (str/replace "\t" "\\t")
      (str/replace "\n" "\\n")
      (str/replace "\r" "\\r")))

;; INTENT: RATCHET-GIT-REASONS-063
(defn census-result [status root origin head report]
  (let [error (:error (:untracked-advisory (meta report)))]
    {:row (str/join "\t"
                    (map tsv-field
                         (concat [(:repo report) (r/redact-userinfo origin) head]
                                 (map report [:redef_files :redef_uses :resolve_files :resolve_uses :parse_errors])
                                 ["-" (:skipped_links report)
                                  (if error "error" (count (:untracked report)))
                                  (count (:skipped_submodules report))])))
     :stderr (if error [(str "ratchet-census/untracked-error " (tsv-field root) " "
                            (r/git-reason error))] [])
     :status (if (pos? (:parse_errors report)) 1 status)}))

;; INTENT: RATCHET-GIT-REASONS-063
(defn census-main [roots]
  (if (empty? roots)
    (do (binding [*out* *err*] (println "Usage: ratchet-census <repo> [<repo> ...]"))
        2)
    (do
      (println "repo\torigin_url\thead_sha\tredef_files\tredef_uses\tresolve_files\tresolve_uses\tparse_errors\terror\tskipped_links\tuntracked\tskipped_submodules")
      (reduce
       (fn [status root]
         (try
           (let [report (inventory root nil)
                 result (census-result status root
                                       (git-value root "config" "remote.origin.url")
                                       (git-value root "rev-parse" "--short" "HEAD") report)]
             (println (:row result))
             (binding [*out* *err*]
               (doseq [line (:stderr result)] (println line)))
             (report-untracked report)
             (doseq [[p message] (:parse_error_files report)]
               (binding [*out* *err*] (println "ratchet-census/parse-error" root p message)))
             (:status result))
           (catch Exception ex
             (println (str/join "\t" (map tsv-field [root "-" "-" 0 0 0 0 0
                                      (str "error: " (ex-message ex)) 0 0 0])))
             1)))
       0 roots))))
