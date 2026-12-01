(ns kaocha-sublime.probe
  "The warm adapter entrance: reserve, reload named namespaces, run, release."
  (:require [clojure.string :as str]
            [kaocha.api :as api]
            [kaocha.classpath :as classpath]
            [kaocha.config :as config]
            [kaocha.plugin :as plugin]
            [kaocha.repl :as repl]
            [kaocha.plugin.run-receipt :as receipt]
            [kaocha-sublime.candidate :as candidate]
            [kaocha-sublime.protocol :as protocol]))

;; INTENT: LOOP-PERF-MODE-008
(defn unskip-meta
  "`cfg` with the metadata keys in `allowed` removed from every :kaocha.filter/skip-meta,
  at the top level and on each suite, so a run focused on ^:perf vars can run them
  although tests.edn skips them in the commit gate."
  [cfg allowed]
  (let [allowed (set allowed)
        strip (fn [m] (cond-> m
                        (contains? m :kaocha.filter/skip-meta)
                        (update :kaocha.filter/skip-meta #(vec (remove allowed %)))))]
    (if (seq allowed)
      (-> (strip cfg) (update :kaocha/tests #(mapv strip %)))
      cfg)))

;; INTENT: LOOP-KAOCHA-HOOKS-057
(defn- configured-probe [options]
  (let [required (:plugins options)
        options (config/normalize (dissoc options :plugins))
        config-file (config/find-config-and-warn (:config-file options "tests.edn"))
        cfg (config/merge-config (config/load-config config-file (select-keys options [:profile]))
                                 options)]
    (-> cfg
        (assoc :kaocha/fail-fast? false)
        (update :kaocha/plugins
                (fn [configured]
                  (let [receipt-plugin :kaocha.plugin/run-receipt
                        plugins (distinct (map plugin/normalize-name (concat configured required)))]
                    (conj (vec (remove #{receipt-plugin} plugins)) receipt-plugin))))
        config/validate!)))

(defn- run-configured [cfg]
  (let [selection (atom nil)]
    (binding [receipt/*probe-selection* selection]
      (try
        {:result (api/run cfg)}
        (catch Throwable t
          (let [{:keys [reason] :kaocha/keys [early-exit]} (ex-data t)
                {:keys [executing?] :as evidence} @selection
                refused? (contains? #{:heap-cap :identity-unproved :nested-probe :protocol-error} reason)]
            (when (instance? InterruptedException t)
              (.interrupt (Thread/currentThread)))
            (cond-> (assoc (dissoc evidence :executing?)
                           :error t
                           :exit (if (and executing? (nil? early-exit) (not refused?)
                                          (not (or (instance? VirtualMachineError t)
                                                   (instance? ThreadDeath t)
                                                   (instance? InterruptedException t))))
                                   1
                                   2))
              refused? (assoc :reason reason))))))))

;; INTENT: AGENT-PROBE-RELOAD-017
(defn run
  "Probe a vector of namespace or namespace/Var symbols, in dependency order.
  Options are Kaocha config overrides, plus :suite (default :unit).
  :all-suites? uses the configured suites and retains their plugins, unless
  :suite is explicitly provided.
  ::allow-meta (a collection of metadata keywords) un-skips tests that tests.edn's
  :skip-meta would skip. Returns :events, :path, :exit, and :result or :error. Relay
  only :events; :exit describes this run, not token-bound image acceptance.
  A typed refusal also returns :reason."
  ([targets] (run targets {}))
  ([targets {:keys [suite] :or {suite :unit} :as options}]
   (let [observed (atom nil)]
     (binding [receipt/*run-observer* observed]
       (try
         (when-not (and (vector? targets) (seq targets) (every? symbol? targets))
           (throw (ex-info "Probe targets must be a nonempty vector of symbols" {})))
         (let [configured? (and (:all-suites? options) (not (contains? options :suite)))
               namespaces (or (when configured? (::reload-order options))
                              (mapv #(if-let [n (namespace %)] (symbol n) %) targets))
               tests (filterv #(or (namespace %) (str/ends-with? (name %) "-test")) targets)
               overrides (assoc (dissoc options :suite :all-suites? ::allow-meta ::reload-order) ::receipt/agent? true)
               cfg (unskip-meta (if configured? (configured-probe overrides) (repl/config overrides))
                                (::allow-meta options))
               others (remove #{suite} (map :kaocha.testable/id (:kaocha/tests cfg)))
               cfg (cond-> (assoc cfg ::receipt/probe-namespaces namespaces
                                      ;; INTENT: AGENT-REQUESTED-SCOPE-020
                                      ::receipt/probe-targets targets)
                     configured? (assoc ::receipt/configured-probe? true)
                     (not configured?)
                     (-> (assoc ::receipt/configured-skip (:kaocha.filter/skip cfg)
                                ::receipt/probe-skipped-suites (vec others)
                                :kaocha.filter/focus (mapv keyword (if (seq tests) tests targets)))
                         (update :kaocha.filter/skip into others)))]
           (doseq [path (distinct (mapcat #(concat (:kaocha/source-paths %) (:kaocha/test-paths %))
                                         (:kaocha/tests cfg)))]
             (classpath/add-classpath path))
           (let [{:keys [result] :as run} (if configured? (run-configured cfg) {:result (api/run cfg)})
                 path (::receipt/path result)
                 r (when path (candidate/read-edn path))
                 outcome (protocol/outcome (:totals r) (:coverage r))]
             (merge {:events (:events @observed) :path path
                     :exit (case outcome :pass 0 (:fail :error) 1 2)}
                    (select-keys r [:probe-target-suites :probe-skipped-suites :probe-unmatched-targets])
                    run)))
         (catch Throwable t
           (let [reason (:reason (ex-data t))]
             (cond-> {:events (:events @observed) :path nil :error t :exit 2}
               reason (assoc :reason reason)))))))))
