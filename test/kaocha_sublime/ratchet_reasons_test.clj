(ns kaocha-sublime.ratchet-reasons-test
  (:require [clojure.edn :as edn]
            [clojure.java.shell :as shell]
            [clojure.string :as str]
            [clojure.test :refer [deftest is]]
            [kaocha-sublime.ratchet :as r]))

;; INTENT-TEST: RATCHET-GIT-REASONS-063
(deftest git-reason-sanitizes
  (is (= "fatal: first second third" (r/git-reason " \tfatal: first\r\n\tsecond\nthird \n")))
  (doseq [url ["https://u:SECRET@h/x?tok=SECRET#SECRET"
               "//SECRET@h/x#SECRET" "ssh://SECRET@h/x?SECRET"]]
    (let [reason (r/git-reason (str "fatal: refused '" url "' today"))]
      (is (not (str/includes? reason "SECRET")))
      (is (str/includes? reason "h/x' today"))))
  (is (= "" (r/git-reason " \r\n\t")))
  (is (= 500 (count (r/git-reason (apply str (repeat 600 "x"))))))
  (is (= "https://h/x" (r/redact-userinfo "https://u:pass@h/x?q#f")))
  (is (= "//h/x" (r/redact-userinfo "//u@h/x#f"))))

;; INTENT-TEST: RATCHET-GIT-REASONS-063
(deftest repository-refusal-keeps-reason
  (let [root (.toFile (java.nio.file.Files/createTempDirectory
                       "ratchet-not-repo-" (make-array java.nio.file.attribute.FileAttribute 0)))]
    (try
      (let [result (r/check {:root root :ratchet :redefs})]
        (is (false? (:ok? result)))
        (is (str/includes? (str result) "not a git repository"))
        (is (str/includes? (str result) "fatal:")))
      (try (r/source-files {:root root})
           (is false "non-repository must throw")
           (catch clojure.lang.ExceptionInfo ex
             (is (= :ratchet-init/not-a-repo (:type (ex-data ex))))))
      (finally (.delete root)))))

(defn cli-eval [form]
  (let [result (shell/sh "bb" "--classpath" "ratchet/src:ratchet/bb" "-e"
                         (str "(require '[kaocha-sublime.ratchet-cli :as cli]) " form))]
    (is (zero? (:exit result)) (:err result))
    (edn/read-string (:out result))))

;; INTENT-TEST: RATCHET-GIT-REASONS-063
(deftest census-tsv-escaping
  (is (= "a\\\\b\\tc\\nd\\re" (cli-eval '(prn (cli/tsv-field "a\\b\tc\nd\re")))))
  (is (= "0" (cli-eval '(prn (cli/tsv-field 0))))))

;; INTENT-TEST: RATCHET-GIT-REASONS-063
(deftest census-untracked-error-result
  (let [[good failed prior-failed parse-failed]
        (cli-eval
         '(let [report {:repo "a\tb" :redef_files 0 :redef_uses 0
                        :resolve_files 0 :resolve_uses 0 :parse_errors 0
                        :skipped_links 0 :untracked [] :skipped_submodules []}
                failed (with-meta report {:untracked-advisory
                                          {:error "git failed: fatal:\nhttps://u:SECRET@h/x?SECRET#SECRET"}})]
            (prn [(cli/census-result 0 "root" "-" "head" report)
                  (cli/census-result 0 "root" "-" "head" failed)
                  (cli/census-result 1 "root" "-" "head" failed)
                  (cli/census-result 0 "root" "-" "head" (assoc failed :parse_errors 1))])))]
    (is (= "error" (nth (str/split (:row failed) #"\t") 10)))
    (is (= "a\\tb" (first (str/split (:row failed) #"\t"))))
    (is (= ["ratchet-census/untracked-error root git failed: fatal: https://h/x"]
           (:stderr failed)))
    (is (= 0 (:status good) (:status failed)))
    (is (= 1 (:status prior-failed) (:status parse-failed)))))
