(ns kaocha-sublime.dynamic
  (:require [edamame.core :as reader]))

;; INTENT: LOOP-DYNAMIC-064
(defn- literal [op arg]
  (let [x (when (and (seq? arg) (= 'quote (first arg))) (second arg))]
    (case op
      (require clojure.core/require)
      (cond (symbol? x) x
            (and (vector? x) (symbol? (first x))
                 (or (= 1 (count x)) (keyword? (second x)))) (first x))
      (when (qualified-symbol? x) (symbol (namespace x))))))

(defn- code? [form]
  (and (coll? form)
       (not (and (seq? form) ('#{comment clojure.core/comment quote} (first form))))))

(defn links
  "Read direct calls only. A computed argument prevents narrowing affected tests."
  [file strict?]
  (let [s (slurp file :encoding "UTF-8")]
    (when (re-find #"(?<![:\w])(require|requiring-resolve)\b" s)
      (let [forms (reader/parse-string-all
                   s {:all true :read-cond :allow :features #{:clj}
                      :auto-resolve #(if (= :current %) 'user %)
                      :readers (fn [_] identity)})]
        (set (for [form (tree-seq code? seq forms)
                   :when (seq? form)
                   :let [op (first form)]
                   :when ('#{require clojure.core/require requiring-resolve clojure.core/requiring-resolve} op)
                   arg (remove keyword? (rest form))
                   :let [target (or (literal op arg)
                                    (when strict?
                                      (throw (ex-info "Computed runtime dependency" {:file file}))))]
                   :when target]
               target))))))

(defn dependents [filemap static-closure changed]
  (let [reverse-links (reduce-kv
                       (fn [m f n]
                         (reduce #(update %1 %2 (fnil conj #{}) n) m (links f true)))
                       {} filemap)]
    (loop [seen (static-closure changed)]
      (let [more (into seen (mapcat reverse-links) seen)]
        (if (= seen more) seen (recur (static-closure more)))))))
