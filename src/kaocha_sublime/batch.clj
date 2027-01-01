(ns kaocha-sublime.batch
  "Short-lived test-only JVM. No warm nREPL, one probe per claim."
  (:require [clojure.edn :as edn]
            [clojure.java.io :as io]
            [clojure.string :as str]
            [kaocha-sublime.probe :as probe]
            [kaocha-sublime.runner :as runner]))

;; INTENT: LOOP-DISPATCH-066
(defn drain! [dir jobs check]
  (doseq [[i target] (map-indexed vector jobs)
          :when (.createNewFile (io/file dir (str i ".claim")))]
    (let [start (System/nanoTime)
          r (check target)]
      (spit (io/file dir (str i ".json"))
            (runner/write-json (assoc r :target target :ms (/ (- (System/nanoTime) start) 1e6)))
            :encoding "UTF-8"))))

(defn- check [worker target]
  (let [{:keys [exit error path result]}
        (probe/run [(symbol target)]
                   {:all-suites? true
                    :plugins [:kaocha.plugin/filter :kaocha.plugin/leak-detection]
                    :kaocha.plugin.run-receipt/dir (str (io/file worker "receipts"))})
        receipt (when path (edn/read-string (slurp path)))]
    (merge {:worker (.getName worker) :path path :counts (:totals receipt)
            :status (cond (:nested-probe-refusals receipt) "unknown"
                          (= 1 exit) "fail"
                          (and (= 0 exit) (not error)) "pass"
                          :else "unknown")}
           (when error {:error (.getMessage ^Throwable error)})
           (when (= 1 exit) (runner/failure-details result)))))

(defn -main [dir worker-id]
  (let [jobs (str/split-lines (slurp (io/file dir "jobs") :encoding "UTF-8"))
        worker (io/file dir worker-id)]
    (drain! dir jobs (partial check worker))
    (shutdown-agents)
    (System/exit 0)))
