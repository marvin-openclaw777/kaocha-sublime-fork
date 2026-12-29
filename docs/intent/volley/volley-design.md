# Lessons from Volley

* LOOP-BB-EXIT-063 pairs a process exit with a private result file. The child
  reports assertions across threads for the duration of one isolated check.
  Callbacks must finish before the test returns. The parent rejects missing or
  conflicting evidence. These checks remain advisory.
