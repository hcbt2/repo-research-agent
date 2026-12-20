# Live v3 comparison

**Provisional.** The four runtimes produced 142 distinct artifacts and 103 matched differences. Only six runs reached DONE. The other 136 returned PARTIAL. Most of the measured coverage change came from static configuration questions. Independent human assessment is outstanding.

The [per-run CSV](v3-runs.csv) includes every repetition, including partial reports. The [manifest](v3-experiment.json) records all runtime revisions and the input and fact digests. See the [protocol and offline checks](V3.md) for the schedule and commands.

## First pass on 20 regression questions

Each runtime answered the same 20 questions once in this table. An unanswered positive checkpoint remains in the coverage denominator. The macro column gives each question equal weight. Correctness and support use the delivered, deduplicated assertions as their denominator. Pending assertions earn no credit. A shorter answer can have high precision while missing most of the question.

| Runtime | DONE | Covered | Macro | Correct | Supported | Pending | Requests | USD | Micro-USD per covered fact |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline a1a7a3e | 1/20 | 26/62 | 26.2% | 126/141 | 121/141 | 4 | 448 | 0.402340 | 15475 |
| Verification a5df613 | 2/20 | 21/62 | 25.0% | 99/106 | 96/106 | 4 | 469 | 0.380453 | 18117 |
| Planning 243ad48 | 2/20 | 20/62 | 24.1% | 94/100 | 91/100 | 3 | 444 | 0.360406 | 18020 |
| Full d12a395 | 1/20 | 37/62 | 36.6% | 74/77 | 73/77 | 0 | 340 | 0.260734 | 7047 |

- The two pressure questions accounted for 21/34 covered facts at baseline and 31/34 in full. The remaining 18 questions went from 5/28 to 6/28. The 35.2% lower first-pass cost coincided with fewer requests and fewer delivered assertions. The study cannot establish equal quality or attribute the difference to a single change.
- The full version had 15 unanswered, 13 unverified and two blocked required tasks. Ten snapshot workers hit the deep-turn limit and eight hit a money or token limit. There was one accepted adversarial checkpoint in each of baseline and full, on different questions. Stale claims were reviewed in 3/4 and 2/4 cases respectively, with zero retained among those reviewed.
- No exploration supplement started in the 39 full runs. Its incremental benefit is unmeasured. The offline success and repeated-source rejection tests cover the behavior separately.
- Without the anonymous reviewer, automatic coverage alone was 4/62, 3/62, 3/62 and 25/62 in table order. Differences in wording and in the structure of configuration facts strongly affect this measure.

## Timing

Times in seconds use nearest-rank percentiles over the same 20 first-pass runs. These sample percentiles describe this execution only. Queue peaks are available only where task events were recorded.

| Runtime | End-to-end P50 / P95 | SKIM P50 / P95 | VERIFY P50 / P95 |
| --- | ---: | ---: | ---: |
| Baseline | 63.014 / 255.853 | 19.684 / 172.891 | 10.903 / 45.769 |
| Verification | 60.712 / 221.849 | 22.593 / 144.325 | 12.941 / 63.691 |
| Planning | 62.983 / 198.215 | 20.907 / 150.373 | 5.070 / 39.199 |
| Full | 51.045 / 95.656 | 18.069 / 52.767 | 5.850 / 16.113 |

Each pressure question ran three times per version, including the first pass. Each run has 17 positive checkpoints. The table lists end-to-end seconds in repetition order and pooled facts over the three repetitions. Both SKIM and VERIFY reached four active workers in each of the six full runs. Neither pressure question used DEEP exploration.

| Question | Baseline seconds | Full seconds | Baseline covered | Full covered |
| --- | --- | --- | ---: | ---: |
| Build backend | 277.353, 233.328, 228.837 | 93.825, 108.197, 101.480 | 35/51 | 44/51 |
| Python floor | 255.853, 180.611, 233.635 | 95.656, 104.594, 87.074 | 35/51 | 48/51 |

One redacted trace from review-flask-dependency reached DONE in 23.505 seconds. One SKIM worker and one research worker preceded two concurrent verification workers. Three semantic reviews supported their claims without revisions. Fifteen requests cost 8,372 micro-USD. The four worker queue waits had a nearest-rank median of 9 ms.

## Five new questions

All five first-pass reports were partial in both versions. The baseline delivered 12 assertions, provisionally judged 12 correct and 12 supported, but omitted both configuration and call-chain answers. Full delivered 11 assertions, with 9 judged correct and 9 supported. The configuration question accounted for both misses. The five inputs have no frozen fact denominator. No coverage or generalization claim follows from the assertion counts. The multi-repository question has two extra repetitions per runtime in the CSV.

## Audit and limitations

The run used deepseek-flash, effort none, offload_reset and price book deepseek-flash-usd-peak-2026-12-07. Up to eight isolated run directories shared a host, the provider account and a preloaded set of 19 verified Git snapshots. Seed 42 determined submission order. Overlap, provider cache, concurrent local tests and a restart can affect timing. Each runtime used its own approved case limits. No historical aggregate was converted into new raw data.

The scorer flagged 962 assertions for anonymous review. The same model family received separate requests containing the question, statements, cited excerpts and relevant reference propositions without version, cost or trace. Labels were bound to the source artifact. Of 943 labels for the final series, four could not be resolved to the correct checkpoint scope. In total 23 assertions remain pending across all runs. Model judgments can share errors with the research model. Human review of uncertain cases, disagreements and a stratified sample is still required. Raw provider responses, labels, local databases and source excerpts stay private.

The formal series used 3,293 model requests. Known usage totals **$2.942725**. Three requests have unknown usage, one in each of the extra repetitions for planning build entry (1), verification build entry (1) and baseline HTTP preparation (2). The first-pass regression table has no unknown usage. Excluded costs comprise $0.000202 for preflight, $0.140031 for screening including pilot labels, $0.188184 for 12 superseded full runs and $0.011365 recorded in the interrupted pilot ledger. The combined recorded subtotal is $3.282507. Provider billing may differ.

An early full runtime (924f7c5) crashed on a model-supplied task ID before plan approval. All 12 completed full pilot runs were set aside and the entire full series ran on d12a395. As a result, full submissions were partly reordered relative to the original schedule. Another restart resumed only missing files after a progress logger encountered unknown usage. Six snapshot profiles in the final full series rejected non-string optional fact metadata. A subsequent patch (ce4233b) discards those untrusted hints while retaining claim and citation validation. The table preserves the evaluated runtime and includes those failures.
