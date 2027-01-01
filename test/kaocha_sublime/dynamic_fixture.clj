(ns kaocha-sublime.dynamic-fixture)

(def captured @(requiring-resolve 'kaocha-sublime.runner-fixture/not-a-test))
