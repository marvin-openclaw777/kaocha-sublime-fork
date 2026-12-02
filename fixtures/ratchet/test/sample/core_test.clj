(ns sample.core-test)
(alter-var-root #'x inc)
(map clojure.core/resolve ['x])
