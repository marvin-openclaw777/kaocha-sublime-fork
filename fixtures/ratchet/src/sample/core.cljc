(ns sample.core)
#?(:clj (with-redefs [x 1] x) :bb (clojure.core/with-redefs-fn {} f))
(requiring-resolve 'a/b)
"with-redefs resolve"
; alter-var-root ns-resolve
#_(with-redefs [x 2] (resolve 'x))
