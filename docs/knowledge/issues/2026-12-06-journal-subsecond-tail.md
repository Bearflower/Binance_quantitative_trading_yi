# Journal subsecond tail must retain microsecond boundaries

Date: 2026-12-06 Asia/Shanghai. Source: 5b25a048; CI47599942460; rollout verified.

Repeated manual HRS review initially found no logs in a narrow recent window. An independent24h review still marked sources unavailable despite thousands of real journal records. Instrumented read_journal showed CalledProcessError only after the preceding records had been read. The last interval was less than a second: floor(start) was later than floor(stop)-1.999999. No missing journal history was demonstrated by that error.

Fix: derive integer epoch microseconds using aware datetime subtraction, preserve the exact start, and convert the exclusive stop to an inclusive stop minus1us. Adjacent2h chunks have a1us endpoint difference with neither gaps nor duplicates. A positive subsecond tail remains a valid journalctl query. Empty intervals issue no query. Do not suppress CalledProcessError, fake logs, or widen a source freshness threshold.

The24h+20us test failed on the actual inverted bounds before the fix. Related78 tests and independent reviewer rerun passed. Real staged read with a20us tail read HRS45137, BTC1674, aggressive1731, new_coin249, AI25140 records without error. The existing deployed r3/classic allocation preview changes were copied from the exact host source and preserved before modifying only this helper.

Deployment scope: one immutable HRS successor based on the verifiedc6 image plus one host file,23 guarded sources, unchanged profile/financial facts/risk policy, fresh HRS boot/generation and natural host observations, atomic host replacement and existing rollback. Never claim production completion from the staged read alone.

Production verified: HRS generation17/boot1/observed2/negative0,23 guards and configuration unchanged; host/container source hashes match; permissions1371/0 and kline-monitor healthy. Final host24h review reads all sources without unavailable. All five deployment layers passed. Evidence: outputs/journal-verification and journal-final-runtime.json.
