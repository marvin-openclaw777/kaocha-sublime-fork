(ns kaocha-sublime.ratchet-cli
  "Babashka-only initialization and read-only census."
  (:require [clojure.java.io :as io]
            [clojure.java.shell :as shell]
            [clojure.pprint :as pp]
            [clojure.string :as str]
            [cheshire.core :as json]
            [kaocha-sublime.ratchet :as r]))

(defn inventory [root dirs]
  (let [scan! #(r/scan (cond-> {:root root :symbols (:symbols (r/kinds %))}
                        (some? dirs) (assoc :dirs dirs)))
        redefs (scan! :redefs)
        resolves (scan! :dynamic-resolve)
        errors (merge (:parse-errors (meta redefs)) (:parse-errors (meta resolves)))]
    {:repo (.getName (.getCanonicalFile (io/file root)))
     :redef_files (count redefs) :redef_uses (reduce + 0 (vals redefs))
     :resolve_files (count resolves) :resolve_uses (reduce + 0 (vals resolves))
     :redefs redefs :dynamic_resolve resolves
     :skipped_links (count (:skipped-links (meta redefs)))
     :skipped_submodules (:skipped-submodules (meta redefs))
     :parse_errors (count errors) :parse_error_files errors}))

(defn consumer-ns [root dirs]
  (let [names (for [[_ file] (r/source-files (cond-> {:root root}
                                             (not= dirs r/default-dirs) (assoc :dirs dirs)))
                    form (r/parse-source (slurp file :encoding "UTF-8"))
                    :when (and (seq? form) (= 'ns (first form)) (symbol? (second form)))]
                (str (second form)))
        chosen (or (first (filter #(str/includes? % ".") names)) (first names)
                   (str/replace (.getName (.getCanonicalFile (io/file root))) #"[^A-Za-z0-9_-]" "-"))
        prefix (first (str/split chosen #"\."))
        prefix (if (re-find #"^[A-Za-z_]" prefix) prefix (str "repo-" prefix))]
    (str prefix ".ratchets-test")))

(defn test-text [ns-name]
  (str "(ns " ns-name "\n"
       "  (:require [clojure.test :refer [deftest is]] [kaocha-sublime.ratchet :as r]))\n"
       "(deftest with-redefs-never-grow (r/is-ratchet-green :redefs \".\"))\n"
       "(deftest dynamic-resolve-only-on-allowlist (r/is-ratchet-green :dynamic-resolve \".\"))\n"))

(def alias-text
  ":ratchets {:extra-deps {io.github.realgenekim/kaocha-sublime-ratchet {:git/url \"https://github.com/realgenekim/kaocha-sublime\" :git/sha \"<sha>\" :deps/root \"ratchet\"}} :extra-paths [\"test\"]}")

(defn kondo-config [root paths]
  {:config-in-ns
   (into (sorted-map)
         (for [path paths
               form (r/parse-source (slurp (io/file root path) :encoding "UTF-8"))
               :when (and (seq? form) (= 'ns (first form)))]
           [(second form) {:linters {:discouraged-var {:level :off}}}]))})

(defn output-files [root dirs report]
  (let [ns-name (consumer-ns root dirs)
        test-path (str "test/" (-> ns-name (str/replace "." "/") (str/replace "-" "_")) ".clj")
        reason (str "baselined " (java.time.LocalDate/now java.time.ZoneOffset/UTC)
                    " by ratchet-init; replace with a real reason or remove")
        data-text (fn [data]
                    (str (when (not= dirs r/default-dirs) (str "^{:dirs " (pr-str dirs) "}\n"))
                         (with-out-str (pp/pprint data))))]
    (array-map
     (:data-file (r/kinds :redefs)) (data-text (:redefs report))
     (:data-file (r/kinds :dynamic-resolve))
     (data-text (into (sorted-map) (map (fn [[p n]] [p {:max n :kind :debt :reason reason}])) (:dynamic_resolve report)))
     test-path (test-text ns-name))))

(defn options [args]
  (loop [args args opts {}]
    (if-let [arg (first args)]
      (cond
        (#{"--write" "--json"} arg) (recur (next args) (assoc opts (keyword (subs arg 2)) true))
        (#{"--root" "--dirs"} arg)
        (let [v (second args)]
          (when (or (nil? v) (str/starts-with? v "--"))
            (throw (ex-info (str "Missing value for " arg) {:type :ratchet-init/usage})))
          (recur (nnext args) (assoc opts (keyword (subs arg 2)) (if (= arg "--dirs") (str/split v #",") v))))
        :else (throw (ex-info (str "Unknown option " arg) {:type :ratchet-init/usage})))
      (do (when-not (:root opts)
            (throw (ex-info "--root is required" {:type :ratchet-init/usage})))
          opts))))

(defn init-main [args]
  (try
    (let [{:keys [root dirs write] json? :json} (options args)
          report (inventory root dirs)
          dirs (or dirs r/default-dirs)]
      (println (str "repo=" (:repo report) " redef_files=" (:redef_files report)
                    " redef_uses=" (:redef_uses report) " resolve_files=" (:resolve_files report)
                    " resolve_uses=" (:resolve_uses report)))
      (if (pos? (:parse_errors report))
        (do (when json? (println (json/generate-string report)))
            (doseq [[p message] (:parse_error_files report)]
              (binding [*out* *err*] (println "ratchet-init/parse-error" p message)))
            2)
        (let [files (output-files root dirs report)
              config (kondo-config root (keys (:dynamic_resolve report)))]
          (when json? (println (json/generate-string (assoc report :files (vec (keys files))))))
          (when-not write
            (doseq [path (keys files)] (println "would-write" path)))
          (when write
            ;; Preflight every destination before creating even a directory.
            (doseq [path (keys files) :when (.exists (io/file root path))]
              (throw (ex-info (str "Refusing to overwrite " path) {:type :ratchet-init/exists})))
            (doseq [[path contents] files]
              (let [file (io/file root path)]
                (io/make-parents file)
                (with-open [out (java.nio.file.Files/newBufferedWriter
                                 (.toPath file) java.nio.charset.StandardCharsets/UTF_8
                                 (into-array java.nio.file.OpenOption [java.nio.file.StandardOpenOption/CREATE_NEW
                                                                      java.nio.file.StandardOpenOption/WRITE]))]
                  (.write out contents))
                (println "write" path)))
            (println "Add deps alias:" alias-text)
            (println "Add to .clj-kondo/config.edn:")
            (pp/pprint config))
          0)))
    (catch Exception ex
      (binding [*out* *err*] (println (or (:type (ex-data ex)) :ratchet-init/error)
                                     (or (:dir (ex-data ex)) "") (ex-message ex)))
      2)))

(defn git-value [root & args]
  (try
    (let [{:keys [exit out]} (apply shell/sh "git" "-C" (str root) args)]
      (if (zero? exit) (str/trim out) "-"))
    (catch Exception _ "-")))

(defn redact-userinfo [url]
  (-> url
      (str/replace #"[?#].*$" "")
      (str/replace #"^((?:[A-Za-z][A-Za-z0-9+.-]*:)?//)[^/]*@" "$1")))

(defn census-main [roots]
  (println "repo\torigin_url\thead_sha\tredef_files\tredef_uses\tresolve_files\tresolve_uses\tparse_errors\terror\tskipped_links")
  (reduce
   (fn [status root]
     (try
       (let [report (inventory root nil)]
         (println (str/join "\t" (concat [(:repo report)
                                          (redact-userinfo (git-value root "config" "remote.origin.url"))
                                          (git-value root "rev-parse" "--short" "HEAD")]
                                         (map report [:redef_files :redef_uses :resolve_files :resolve_uses :parse_errors])
                                         ["-" (:skipped_links report)])))
         (doseq [[p message] (:parse_error_files report)]
           (binding [*out* *err*] (println "ratchet-census/parse-error" root p message)))
         (if (pos? (:parse_errors report)) 1 status))
       (catch Exception ex
         (println (str/join "\t" [root "-" "-" 0 0 0 0 0
                                  (str "error: " (str/replace (ex-message ex) #"[\t\r\n]" " ")) 0]))
         1)))
   0 roots))
