(ns kaocha-sublime.ratchets-test
  (:require [clojure.test :refer [deftest]]
            [kaocha-sublime.ratchet :as r]))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest with-redefs-never-grow
  (r/is-ratchet-green :redefs "."))

;; INTENT-TEST: RATCHET-REDEFS-NEVER-GROW-060
;; INTENT-TEST: RATCHET-DYNAMIC-RESOLVE-ALLOWLIST-061
(deftest dynamic-resolve-only-on-allowlist
  (r/is-ratchet-green :dynamic-resolve "."))
