# KScript Linux host benchmark

[GitHub run 52138849019](https://github.com/orimovo/kscript-lang/actions/runs/52138849019) used the same [candidate](https://github.com/orimovo/kscript-lang/tree/bf6369330d35249a17aa1f53da7b75ba5d9c5f20) and [Scurry action](https://github.com/orimovo/scurry/tree/4e22e41840e219739df02840a30f751086a9ecf0) for all four measurements. Each measurement used one producer, a fixed pool of native Ubuntu 24.04 x86-64 workers and one final verifier. Rust 1.95.0 and nextest 0.9.154 ran the host suite.

| Workers | Runnable cache | Producer | Last worker ready | First tests | Last tests complete | Verified wall time | Runner minutes |
|---:|---|---:|---:|---:|---:|---:|---:|
| 4 | Cold | 159s | 19.5s | 156.6s | 321.3s | [5m 36s](https://github.com/orimovo/kscript-lang/actions/runs/52138849019/job/161224903903) | 22.87 |
| 8 | Cold | 158s | 23.1s | 154.7s | 251.0s | [4m 33s](https://github.com/orimovo/kscript-lang/actions/runs/52138849019/job/161224455236) | 33.97 |
| 4 | Warm | 20s | 22.2s | 20.7s | 189.8s | [3m 24s](https://github.com/orimovo/kscript-lang/actions/runs/52138849019/job/161226268227) | 12.05 |
| 8 | Warm | 24s | 26.8s | 24.5s | 115.7s | [2m 18s](https://github.com/orimovo/kscript-lang/actions/runs/52138849019/job/161225361207) | 13.80 |

All four timing artifacts contained the same 3,022 successful test IDs. The fastest run saved 135 seconds compared with its cold counterpart. Both warm producers logged exact cache hits. The [regular branch workflow](https://github.com/orimovo/kscript-lang/actions/runs/52138848898) ran alongside this trial for 8m 41s and included additional checks such as lint, default features and offline catalogue tests. Its duration measures a broader workload.

Each row is one observation. The worker pools ran concurrently with each other and with other repository activity. Elapsed time starts when the first job in that group starts. It ends at verifier completion and excludes initial queue delay. Producer duration measures that job alone. Readiness, first test start and last test completion use the worker logs relative to the group's start. Runner minutes sum all job durations, including warmup and waiting.

## Method

- The two cold producers independently compile the same selection, each without a Scurry archive restore. Both upload their runnable archive and seed separate caches. Their workers check prerequisites and prepare the catalogue while Cargo compiles.
- Each warm group requires its corresponding exact GitHub cache hit. The producer re-lists tests and rebuilds the plan. All workers execute their assignments again. The tool installer and catalogue step run in all variants.
- The scheduler uses [historical nextest durations](https://github.com/orimovo/kscript-lang/blob/bf6369330d35249a17aa1f53da7b75ba5d9c5f20/.scurry/timings.json) from a previous run, longest first. Every worker uses nextest's default profile and JUnit output. Scurry rejects missing, duplicate, unexpected, failed or skipped results among the assigned active cases.
- The [benchmark workflow](https://github.com/orimovo/kscript-lang/blob/bf6369330d35249a17aa1f53da7b75ba5d9c5f20/.github/workflows/scurry-suite.yml) uses the composite action with a static matrix. The packaged workflow adds a matrix planning job. The separate tools cache and failure notifications were added after the benchmark pin.

## Reproduction

Re-run all jobs of the linked workflow together while GitHub allows reruns. The cache key includes the attempt number, so each rerun seeds fresh archives. To reproduce independently, copy the two scurry workflow files and the .scurry directory from the candidate into an isolated branch of the same source revision. Adapt the push filter to that branch. Keep the toolchain, action pins, history and worker counts fixed.

Compare the four timing artifacts by exact test ID set. Check each producer log for compilation or an exact restore. Use job start and end timestamps from the Actions API to recompute durations.

Do not extrapolate these numbers to full CI or to other repositories. The earlier four-partition control used a different revision. Establish repeatability with matched controls before replacing any required check.

## Tagged beta follow-up

[Run 52140652969](https://github.com/orimovo/kscript-lang/actions/runs/52140652969) checked out the same candidate and required the exact two warm runnable archives from the original trial. Scurry beta scheduled long tests first inside each nextest process, weighted the six existing exclusive cases at four slots each, and saved successful timing samples for future runs. The benchmark also enabled the existing KScript helper that links multiple explicit native probes together while running each in a separate process. VM and fast backend cases still ran separately. Production settings and required workflows did not change.

| Warm pool | First version | Tagged beta | Beta runner minutes |
|---|---:|---:|---:|
| 4 workers | 3m 24s | [2m 51s](https://github.com/orimovo/kscript-lang/actions/runs/52140652969/job/161229597849) | 10.70 |
| 8 workers | 2m 18s | [2m 05s](https://github.com/orimovo/kscript-lang/actions/runs/52140652969/job/161229282474) | 13.17 |

The 8-worker typed-list test took 5.83s compared with 37.94s previously. The size-limit test took 9.42s compared with 27.16s. The two 4-worker measurements showed the same direction. These changes include both scheduling and native batching. A separate controlled experiment would be needed to isolate either effect.

The [repeat producer](https://github.com/orimovo/kscript-lang/actions/runs/52140652969/job/161229412369) restored both caches and planned from 6,044 timing samples across 3,022 test IDs. The first observation was the checked-in history. The second came from verified beta results.

The [eight-worker repeat](https://github.com/orimovo/kscript-lang/actions/runs/52140652969/job/161230242994) took 2m 18s and 13.87 runner minutes. All three beta runs had the original 3,022 successful IDs. The repeat verified history reuse but did not improve on 2m 05s. Its slowest worker ran tests for 91 seconds, including a 48.4-second documentation case. The typed-list and size-limit cases remained at 5.82s and 6.04s.

## Full CI controls

These are full manual dispatches. Each pair uses the same product sources. The Lang control enables the same site and compatibility gates on manual dispatch as the candidate. Libraries runs its original workflow unchanged as the control. Both require a passing ci-ok. The workflows exercised multiple scheduling changes together, including native partitions, Linux packaging and compatibility work in Lang. These measurements cannot isolate the effect of Scurry alone.

| Repository | Original | First rollout | Runner minutes, original to rollout |
|---|---:|---:|---:|
| Lang | [8m07s](https://github.com/orimovo/kscript-lang/actions/runs/52142962839) | [7m17s](https://github.com/orimovo/kscript-lang/actions/runs/52142348337) | 220.3 to 250.4 |
| Libraries | [8m56s](https://github.com/orimovo/kscript-libraries/actions/runs/52142970175) | [10m11s](https://github.com/orimovo/kscript-libraries/actions/runs/52142150730) | 135.3 to 142.9 |

The last original Lang Linux host job finished at 483 seconds. In the rollout the Scurry verifier finished at 255 seconds, with all 3,022 active IDs. Offline checks ran separately. The macOS host suite finished at 432 seconds.

The Libraries ten-worker pool finished at 395 seconds and reported all 109 assignments. The original 99 service commands include one generator suite now split into eleven groups. The real relay idle check still runs separately. The services gate finished at 520 seconds, compared with 529 seconds for the last original service job. The unchanged Intel desktop chain finished at 598 seconds, up from 443. This sample was slower overall.

### Compare two runs

Run these from the repository root with Python and an authenticated GitHub CLI while the runs remain available.

```sh
python3 benchmarks/compare.py orimovo/kscript-lang 52142962839 52142348337 --gate ci-ok
python3 benchmarks/compare.py orimovo/kscript-libraries 52142970175 52142150730 --gate ci-ok
```

The script checks workflow path, event and successful first attempts. Wall time covers the first active job start through the last job completion. Runner minutes sum overlapping jobs separately. Initial queue delays are excluded. Check the source changes, selected tests and cache state separately. Job counts can change with partitioning. A successful comparison alone cannot establish equal coverage. These individual observations include hosted runner variation and uncontrolled dependency caches.
