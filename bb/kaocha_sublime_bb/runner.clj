(ns kaocha-sublime-bb.runner
  (:require [cheshire.core :as json]
            [clojure.set :as set]
            [clojure.string :as str]
            [clojure.test :as t]))

;; INTENT: LOOP-BB-AUTHORITY-039
(defn- selection [targets]
  (reduce (fn [groups target]
            (let [[n v] (str/split target #"/" 2)
                  n (symbol n)
                  tests (filter (comp :test meta) (vals (ns-interns n)))]
              (if v
                (if-let [test (some #(when (= v (str (:name (meta %)))) %) tests)]
                  (update groups n (fnil conj []) test)
                  (reduced {:error (str "no such test var: " target)}))
                (update groups n (fnil into []) tests))))
          {} targets))

(defn- printed [x]
  (binding [*print-length* 20 *print-level* 5]
    (let [text (pr-str x)] (subs text 0 (min 600 (count text))))))

(defn- failure [{:keys [type message expected actual line] :as event} test-var]
  (let [{:keys [file ns name] :as m} (meta test-var)
        line (or line (:line m))]
    {:kind (clojure.core/name type) :test (when name (str ns "/" name))
     :file file :line line :at (when file (str file (when line (str ":" line))))
     :message message :context (str/join " > " (reverse t/*testing-contexts*))
     :expr (when (contains? event :expected) (printed expected))
     :expected (when (contains? event :expected) (printed expected))
     :actual (when (contains? event :actual)
               (if (instance? Throwable actual) (str actual) (printed actual)))}))

;; INTENT: LOOP-BB-SHADOW-044
(defn- test-id [v]
  (let [{:keys [ns name]} (meta v)]
    (str ns "/" name)))

(defn- run-selection [groups]
  (let [selected (into #{} cat (vals groups))
        executed (atom #{})
        counts (atom {:tests 0 :assertions 0 :pass 0 :fail 0 :error 0 :pending 0})
        failures (atom [])
        ;; INTENT: LOOP-BB-PARITY-046
        evidence (atom [])
        active (atom nil)
        before (volatile! {})]
    (letfn [(report-receipt [{:keys [type var] :as event}]
              (case type
                :begin-test-var (do (reset! active var)
                                    (vreset! before @counts)
                                    (swap! counts update :tests inc))
                :end-test-var
                (do
                  (reset! active nil)
                  (when (= (:assertions @before) (:assertions @counts))
                    (report-receipt
                     {:type :fail :test-var var
                      :message "Test ran without assertions. Did you forget an (is ...)?"}))
                  (let [delta #(- (% @counts) (% @before))]
                    (swap! evidence conj
                           {:test (test-id var) :assertions (delta :assertions)
                            :verdict (cond (pos? (delta :error)) "error"
                                           (pos? (delta :fail)) "fail"
                                           :else "pass")})))
                (:pass :fail :error)
                (do (swap! counts #(-> % (update type inc) (update :assertions inc)))
                    (when (and (not= type :pass) (< (count @failures) 10))
                      (swap! failures conj (failure event (or (:test-var event) (first t/*testing-vars*) @active)))))
                nil))
            (report [{:keys [type var] :as event}]
              (when (= :begin-test-var type)
                (swap! executed conj var))
              (report-receipt event))]
      ;; One process per selection. Joined Java threads lack the test thread's bindings.
      (with-redefs [t/report report]
        (binding [t/*report-counters* (ref t/*initial-report-counters*)]
          (doseq [vars (vals groups)]
            (try (t/test-vars (distinct vars))
                 (catch Throwable e
                   (report {:type :error :actual e :message "Uncaught fixture exception"})))))))
    (let [{:keys [tests fail error]} @counts
          empty-targets (keep (fn [[n vars]] (when (empty? vars) (str n))) groups)
          unexecuted (map test-id (set/difference selected @executed))
          missing (seq (take 10 (sort (concat empty-targets unexecuted))))
          complete? (and (not missing) (= tests (count selected) (count @evidence)))
          status (cond (pos? (+ fail error)) "fail"
                       (or (not complete?) (zero? tests)) "unknown"
                       :else "pass")]
      (cond-> {:status status :counts @counts :failures @failures
               :tests (vec (sort (map test-id @executed)))
               :test-evidence @evidence
               :test-evidence-complete complete?
               :failures-omitted (- (+ fail error) (count @failures))}
        (not= status "pass") (assoc :stage "run")
        (zero? tests) (assoc :error "No tests ran")
        missing (assoc :error (str "No tests ran for: " (str/join ", " missing)))
        (and missing (= status "unknown")) (assoc :cause "selected-tests-not-executed")))))

(defn- check [targets]
  (let [load-error (try
                     (doseq [n (distinct (map #(first (str/split % #"/" 2)) targets))]
                       (require (symbol n)))
                     nil
                     (catch Throwable e (str e)))]
    (if load-error
      {:status "unknown" :stage "load" :error load-error}
      (let [groups (selection targets)]
        (if-let [error (:error groups)]
          {:status "fail" :stage "focus" :error error}
          (run-selection groups))))))

(defn -main [_ result-file & targets]
  (let [result (binding [*out* *err*] (check targets))]
    (spit result-file (json/generate-string result))
    (System/exit (case (:status result) "pass" 0 "fail" 1 2))))
