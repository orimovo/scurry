# Scurry

A GitHub Action that starts test workers while a producer builds, balances work by recorded duration and verifies every assigned result. Runs on standard GitHub-hosted Ubuntu runners without an external scheduler. No Scurry installation required.

## Release tags

Use `orimovo/scurry@latest` for automatic updates. This tag follows the
most recently published numbered beta or stable GitHub release, including
a beta published after a stable release. Drafts and tag pushes alone do
not move it. The same tag works on subactions and reusable workflows.
Use a numbered tag such as `v0.3.0-beta.7` for rollback or a full commit
SHA for immutable or privileged workflows. If publishing with the repository
GITHUB_TOKEN, also dispatch Update latest from main after publication.

## Use the packaged workflow

Add this to your project's GitHub Actions workflow and commit a config like the one below. The packaged workflow requests `pull-requests: read` for its producer even when merged reuse is off. Include that permission in the calling workflow.

```yaml
on: [push, pull_request]
permissions:
  actions: read
  contents: read
  pull-requests: read
jobs:
  test:
    uses: orimovo/scurry/.github/workflows/run.yml@latest
    with:
      config-file: scurry.yml
```

Alternatively, replace the config-file input with `config: |` and indent the same YAML underneath. The packaged workflow reads the worker count in a small initial job. Then the producer and workers start together. For the fastest startup define your own static matrix and use the composite action directly.

See [the runnable example](.github/workflows/test.yml) for a two-worker smoke test. Replace `uses: ./` with `uses: orimovo/scurry@latest` in your project. Grant the workflow `contents: read` and `actions: read`. Check out the same candidate in every job. Give each suite a distinct group.

## Configure once

Pass the same YAML or JSON to each role using `config: |` or commit it as `scurry.yml` and set `config-file: scurry.yml`. Paths are relative to the checkout. The [Rust example](examples/nextest.yml) installs cargo-nextest by digest on standard x86-64 Ubuntu runners. Copy it to `scurry.yml` and enable JUnit in `.config/nextest.toml`:

```toml
[profile.default.junit]
path = "junit.xml"
```

If nextest is already installed, this shorter config works too.

```yaml
workers: 4
strategy: duration
# history: timings.json
prepare: cargo nextest --version
build: cargo nextest archive --locked --archive-file "$SCURRY_ARCHIVE"
```

## Using the composite action directly

The packaged workflow handles these steps automatically. For a static matrix, follow the [tested KScript example](benchmarks/kscript.md).

1. Start one job with `role: producer`. It prepares, builds, lists active tests, creates a plan and uploads an immutable bundle. This job also acts as the broker.
2. Start a sibling matrix with `role: worker` and `index: ${{ matrix.index }}` for indices 0 through 3. No dependency on the producer. Workers prepare, wait for the run's bundle and execute their exact selections. Allow enough concurrent jobs for the producer. Polling defaults to 10 seconds for up to 600 seconds and consumes GitHub API quota.
3. Start `role: verify` after both jobs. Require all three jobs to pass. The verifier rejects incomplete and duplicate assignments and unexpected results. The timings artifact is a JSON map of successful test IDs to seconds. Save it as the optional history file for a future run. Without history Scurry balances by count. Re-run all jobs together.

If a required input, Preflight payload, producer bundle or worker result
fails to upload, Scurry retries just that upload once. GitHub supplies the
step outcome without an error category, so persistent errors also get one
retry. Both attempts use the same immutable name. A collision or a second
failure stops the job. Early Preflight reuse still requires the successful
upload's numeric artifact ID in the producer log.

For other languages set `adapter: command`. Build writes a payload to `$SCURRY_ARCHIVE`. The discover command writes a JSON object keyed by unique active test ID to `$SCURRY_INVENTORY`. Execute reads the array at `$SCURRY_PLAN` indexed by `$SCURRY_INDEX`, runs those tests, exits nonzero on failure and writes a JSON map of successful IDs to seconds to `$SCURRY_RESULT`. See the smoke workflow.

## Start a worker before its inputs arrive

Give the job `actions: read` and `contents: read`. Start it alongside its
producers and prepare tools first. Wait immediately before downloading.
Keep the producer and every worker in the final required gate. A file
arriving does not mean the producer has finished all its checks.

```yaml
- uses: orimovo/scurry/wait-artifacts@v0.3.0-beta.9
  with:
    names: |
      cli-${{ github.run_attempt }}
      fixtures-${{ github.run_attempt }}
    timeout: 300
    interval: 6
- uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333
  with:
    name: cli-${{ github.run_attempt }}
    path: bin
```

## When GitHub is slow or late

Scurry's reads of artifacts and job states are safe to repeat. Each request
has its own timeout. Timeouts, broken connections, server errors and rate
limits (honouring `Retry-After`) are tried again with a growing pause, up to
8 consecutive failures. A wait never runs past its `timeout`, and each step
that downloads worker files has 20 minutes. Workers and the
verifier download their files with the same retries, including an artifact
GitHub does not list yet, and check each archive's size and SHA-256 digest.
That needs `actions: read` on those jobs. A refused request (401, 403 or a
missing repository or run) and a wrong digest fail at once. When a limit is
reached the error names what was awaited and what GitHub last said.

A producer that fails before publishing wakes its workers. One that is
cancelled or skipped publishes nothing. To end those waits early too, set
`producers` on the worker to the job display names, one per line, for
example `producers: build`. The names must match one job each, and the job
needs `actions: read`. Without it the wait ends at `timeout`.

## What a wait covers

Waits cover exact, unexpired names in the current run. Use attempt-specific
names for a full rerun. If partial reruns need immutable same-run inputs
with stable names, set `producers` to their job display names, one per line.
On the first attempt, files can arrive while producers are still testing. After 30 seconds the worker also checks for failed producers at most once every 45 seconds and stops if one failed.
On retries the latest matching jobs must succeed first. Multiple live artifacts with the same requested name fail closed. By default the polling interval grows from 6 to 12 seconds during the first three minutes, then up to 45 seconds on longer builds. The action reports elapsed wait time and poll count. Keep publication
jobs downstream of every validation gate. A timeout fails the step unless
the caller explicitly provides a fallback.

For a producer that often restores a warm cache, set `fast-start: true`
and `interval: 30` on the worker action or on `wait-artifacts`. Both check
immediately, then at 10, 20 and 30 seconds, followed by the normal polling
schedule. The early checks apply only to intervals of at least 30 seconds
and are off by default. They share the existing deadline. An API error
cancels the remaining early checks. Each waiting worker can make up to two
extra polls, so consider the API budget on large matrices.

## Caching

The producer accepts `cache-mode` and `cache-key`. Default off. Seed builds cold and saves, require demands an exact hit, auto restores or builds. Use a unique key for all build inputs including the candidate tree, compiler, OS, target, feature set, paths and catalogue. Set tools-key and tools-path for a separate layer restored before prepare. The producer saves those paths after prepare. Include the tool versions and dependency lock digest in the key. Make prepare check the restored tools and install missing ones. Keep secrets and executable code from untrusted sources out of caches. Never trust a cache from an untrusted producer. Test results are always recomputed.

This experimental version uses fixed assignments per run. A failed worker fails the run. Treat config as executable repository code and never run untrusted branches under privileged triggers. Requires Python 3, Ruby for YAML and the GitHub CLI, all provided on standard Ubuntu runners.

## Timing history

Set a stable `history-key` in the config. Choose a different name for each suite, feature profile and toolchain family. Scurry adds the OS and architecture. The default window holds the last five successful observations per test. Use `statistic: mean` for the arithmetic average or `median` for less sensitivity to outliers.

```yaml
history-key: linux-host-rust195
window: 5
statistic: median
slots: 4
prioritize: true
```

If two execution modes have different timings, pass an input such as
`history-key: suite-batched` to the reusable workflow. When using the action
directly, pass the same key to both `producer` and `verify`. Workers use the
producer's plan and need no change. A nonempty input overrides the configured
`history-key`. It accepts 1–100 ASCII letters, digits, underscores, dots or
hyphens. Leave it empty to keep the suite's usual settings. The override
rejects an explicit `history` file to prevent mixing timings from another mode.

When the verifier and producer use different operating systems, opt in to a
shared timing cache. For example, a macOS package suite verified on Linux
can set these fields in its config file or inline config.

```yaml
history-key: mac-packages
history-platform: macOS-ARM64
```

Choose the platform that runs the tests. Supported values are `macOS-ARM64`,
`macOS-X64`, `Linux-ARM64` and `Linux-X64`. Both cache endpoints must run on
Linux or macOS with compatible compression. The reusable workflow also
accepts `history-platform`. When using the action input directly, set the
same value on both `producer` and `verify`. A nonempty input overrides the
configured platform. Leave it unset to keep each runner's existing history.

This changes only the timing cache. Both ends reserve an otherwise absent
`.scurry-history.json` in the workspace during transfer so the cache path
matches across runner images. The first run can start cold. Runnable archives,
tools and Preflight keep their own keys and checks.

The verifier saves a new immutable snapshot only after exact coverage passes. Pull requests can read permitted history but do not publish timing snapshots. GitHub cache visibility applies across branches. Concurrent runs can start with the same history and the latest saved snapshot wins. History is a scheduling hint. An empty cache falls back to the optional history file, then to balanced counts. Changing source invalidates the runnable archive when keyed correctly, while durations remain useful.

The nextest adapter starts longer tests first using a lower-priority tool config. Repository overrides take precedence. To account for tests that occupy an entire worker, provide `slots` and an `exclusive` list of exact IDs already marked exclusive by your test engine. This changes the expected cost only. Use `prioritize: false` to compare with native scheduling.

## Independent producers and language adapters

The packaged workflow starts an extra job for each entry in `required`. Each command writes regular files to its own output directory. Scurry checks paths, SHA-256 digests and executable flags before making the files available to workers. By default the main build runs concurrently. Set `build-needs-inputs: true` when the build also needs these files. Include their identity in the runnable cache key.

```yaml
required:
  fixtures: ./ci/fixtures "$SCURRY_OUTPUT"
  helpers: ./ci/helpers "$SCURRY_OUTPUT"
```

Worker commands see `$SCURRY_INPUTS/fixtures` and `$SCURRY_INPUTS/helpers`. With nextest the test processes inherit these paths. See the [two-producer example](.github/workflows/example.yml), [Python unittest](examples/python) and [Node test runner](examples/node). The Python example schedules methods and the Node example schedules files. These are examples of the command interface.

## Reuse a public build across repositories

Both repositories must trust the entire source workflow and belong to the same account. Use a dedicated producer on a default branch push. Add these inputs to its reusable workflow call alongside the config.

```yaml
with:
  config-file: .scurry.yml
  export-artifact: true
  share-key: linux-24.04-compiler-v3-<complete-input-digest>
```

In the consumer, pin the exact source revision you want to run. Replace both placeholders. Keep the Scurry action on the release tag.

```yaml
jobs:
  test:
    uses: orimovo/scurry/.github/workflows/run.yml@v0.3.0-beta.7
    with:
      config-file: .scurry.yml
      share-key: linux-24.04-compiler-v3-<complete-input-digest>
      reuse-from: my-org/tools/.github/workflows/build.yml@<40-character-source-commit>
    secrets:
      reuse-token: ${{ secrets.SCURRY_READER }}
```

Give the reader only Actions read and Contents read on the public source. Keep project code and earlier steps trusted. Only default branch pushes attempt exchange. A missing token, expired artifact, API error, incompatible identity or failed integrity check runs the local build. Use the default cache-mode of `off` for these jobs. Tools and timing caches still work. Imported payloads cannot be re-exported. The producer action reports `shared-hit` on success.

Scurry checks owner ID, source repository, default branch ancestry, workflow path, successful push, revision, attempt-specific name, runner OS and architecture, GitHub archive digest and payload digest. Exports expire after three days and payloads are limited to 512 MiB. This verifies transport and run identity. It cannot prove that a trusted workflow built the right thing. Derive the key from every relevant input including sources, dependencies, required outputs, runner image, target, toolchain and flags. Use one unique identity per exported payload. Never include secrets. Only the runnable file is shared. Discovery, scheduling, execution and verification still run in the consumer.

### Exchange one file independently of test sharding

Use `exchange` to transfer a locally built file from a trusted public workflow
in the same account. Save only on the default branch, on push, schedule or
manual dispatch. Give the job a stable name such as `compiler`. Compute the
same complete build identity on both sides, including the exact toolchain,
build recipe, source, dependencies and runner image.

```yaml
- uses: orimovo/scurry/exchange@latest
  with:
    mode: save
    path: host.tar
    key: ${{ steps.build.outputs.key }}
```

In an isolated read-only consumer, pass the exact producer job name and
40-character commit. Supply a source reader with Actions and Contents read
access if the default `github.token` cannot read the artifact and job log.
Keep any reader secret out of untrusted jobs.

```yaml
- id: host
  uses: orimovo/scurry/exchange@latest
  with:
    mode: restore
    path: host.tar
    key: ${{ steps.inputs.outputs.key }}
    source: my-org/tools/.github/workflows/build.yml@${{ steps.inputs.outputs.sha }}
    source-job: compiler
    token: ${{ secrets.SCURRY_READER }}
- if: steps.host.outputs.hit != 'true'
  run: ./build-host.sh
```

Use a fresh workspace-relative path with an existing parent. A miss leaves
the destination untouched. The consumer must build locally on any miss and
validate its own archive contents before use. The action never executes the
file. The normal owner, revision, attempt, OS, architecture and digest checks
apply. The producer must be a successful GitHub-hosted job in a completed,
successful run. The upload ID in that job's log must match the artifact.
Missing logs or more than 100 jobs in the source run result in a miss. The
save step returns `artifact-id`. The file expires after three days. Keep
imported files out of signing jobs and never export them again.

## Compare full workflows

[Full CI measurements and reproduction commands](benchmarks/kscript.md#full-ci-controls) include elapsed time and aggregate runner minutes. Use `python3 benchmarks/compare.py OWNER/REPO ORIGINAL_RUN_ID CANDIDATE_RUN_ID --gate ci-ok` with your own required job name. Check test coverage in both runs independently.

## Preflight (beta)

Set `preflight` on the Scurry action or reusable workflow. The default is
`off`. Use `save` on same-repository pull requests to main in
`.github/workflows/prebuild.yml`, and `restore` in read-only merge CI.
Check out the exact PR head when saving. Cancel superseded runs by PR number.
The reusable workflow selects the head automatically for saves.

```yaml
- uses: orimovo/scurry@v0.3.0-beta.7
  with:
    role: producer
    config-file: scurry.yml
    preflight: restore
    preflight-key: ${{ steps.identity.outputs.key }}
```

For a build-only PR job, run the same build command and save its output
without launching workers. To restore a standalone file, use this same
step with `restore` and build locally unless `steps.bundle.outputs.preflight-hit == 'true'`.
Validate the file format before installing it.

```yaml
- id: bundle
  uses: orimovo/scurry@v0.3.0-beta.7
  with:
    role: preflight
    preflight: save
    preflight-path: target/tests.tar.zst
    preflight-key: ${{ steps.identity.outputs.key }}
```

Supply the same nonempty key on both sides. Include every external input,
compiler version, target, flags and any embedded paths or commit IDs.
Scurry adds the tracked Git tree, OS, architecture and hosted image version.
Optional `preflight-exclude` accepts whitespace-separated literal paths
only for files you have verified cannot affect the build.

Use checkout depth 2 or greater for Mergify merge-queue pushes. The second
parent must be the latest PR head. A manual dispatch on a non-main,
non-default branch can benchmark its own PR head. Grant contents and
Actions read access. By default only a successful matching PR workflow in this repo,
its current attempt and a digest-verified artifact qualify. Artifacts
expire after two days. Each contains one regular file of at most 1 GiB.
Trust all same-repo PR authors and their workflows. Never consume these
outputs in privileged jobs, signing or releases.

Once Scurry verifies the producer, the archive download has a 45-second
budget. For archives up to 32 MiB, the first request gets up to 15 seconds.
A timeout or failed transfer can retry once with the remaining time, using
the same artifact ID and a fresh file. Larger downloads keep one 45-second
request. A wrong size or digest, malformed archive or failed provenance check
goes straight to the local build. Timeout messages distinguish metadata,
producer receipts and the archive transfer.

For early reuse set `preflight-early: true` on both save and restore. Use this
only for independent builds on trusted GitHub-hosted runners. A successful
job in a still-running PR workflow can supply its own artifact. Scurry checks
the exact attempt and runner, then matches the upload ID in that job's log.
The job must complete all validation before succeeding. Do not rely on
another job to approve the artifact. A later failure elsewhere does not
revoke an earlier transfer. Inaccessible receipts, failed workflows or more
than 100 jobs or artifacts cause a local build. Keep all merge checks enabled.

On a miss the producer continues with its usual cache and local build.
Seed and require modes retain their original behavior. A hit skips only
the build. Discovery, scheduling, test execution and coverage checks run
again. Count PR jobs as well as queue jobs when comparing runner time.

### Opt in to reuse after a direct merge

Use this only for isolated, read-only tests in a repository where all
same-repository PR authors and build inputs are trusted. A merged PR build
runs with the consumer's privileges. Keep secrets, writable tokens, release
artifacts, signing and deployment outside this path. Build from a clean
checkout without stale PR caches. Scurry cannot infer whether a workflow
publishes files or has credentials.

In `.github/workflows/prebuild.yml`, set the top-level run name exactly:

```yaml
run-name: Scurry PR ${{ github.event.pull_request.number }} at ${{ github.sha }}
```

Save the checked-out PR head with `preflight-early: true` to generate the
producer receipt. In the main push job, use checkout depth 2 or more, grant
only `contents: read`, `actions: read`, `pull-requests: read` and specify:

```yaml
with:
  role: preflight
  preflight: restore
  preflight-merged: true
  preflight-early: true
  preflight-path: target/tests.tar.zst
  preflight-key: ${{ steps.identity.outputs.key }}
```

Scurry requires exactly one merged PR for the push to the default branch
`main`. The PR branch can be deleted. In a two-parent merge the second
parent must be the PR head. Its Git tree, the synthetic merge tree used by
the PR workflow and the pushed tree must match. Only `preflight-noninputs`
can relax this check for two-parent merges.

Single-parent pushes still build locally by default. To include exact
squashes, add `preflight-single-parent: true` to the restore inputs above.
This also requires `preflight-merged: true` and `preflight-early: true`.
The push must advance main by one commit without force.
Scurry checks GitHub's PR and commit records. The PR must have closed and
merged at the pushed commit. The previous main commit must be the pushed
commit's only parent, the PR base and the synthetic merge's first parent.
The synthetic merge's second parent must be the PR head. All three trees
must match in full, including paths listed in `preflight-noninputs` and
`preflight-exclude`. A single-commit rebase with identical evidence has
the same rules. Scurry never guesses from a commit message or fetches
the PR branch into the checkout.

Both paths require the same build key and a successful same-repository
Preflight run before merge, including a GitHub-hosted job with the matching
upload receipt. Missing or conflicting evidence triggers the usual build
path. Use cache mode `off` for an unconditional local build on a miss.
Cross-repository imports and exports disable this option. A hit still runs
all tests.

### Keep unrelated merges out of a build key

Set `preflight-noninputs: progress site` on both save and restore to ignore
those top-level names in the PR head, workflow tree and accepted two-parent
merge. Single-parent pushes still require identical whole trees.
Use this only for directories no build step reads, including indirect reads
by generators, build scripts and configuration. For example, a binary may
ignore a tests directory only if it embeds no fixtures from there. A test
archive must include the tests it runs.

The sorted list is part of the key. All other roots remain inputs, including
new files, hidden paths such as `.github`, modes and nested tree IDs. Only
literal non-hidden root names are accepted. Included symlinks are unsupported
with this option. An incomplete workflow tree or different input triggers
a local build. The default remains exact whole-tree matching on main.
The option never skips tests or changes release policy.

### Check for a concurrent merge

From a trusted Scurry checkout with authenticated GitHub CLI access, run
`python3 -I merge_guard.py OWNER/REPO 42` immediately before a direct merge.
This reads only metadata. It checks that the PR includes current main, that
its latest Preflight succeeded for the exact head and merge tree, and that
both refs still match at the end.

| Exit | Result |
| --- | --- |
| 0 | Preflight is ready for the printed head and base |
| 1 or 2 | API failure or invalid inputs or provenance |
| 3 | Stale branch, changed refs or outdated merge build |
| 4 or 5 | Missing or pending Preflight, or unsuccessful Preflight |
| 6 | Branch update requested |

Add `--update` to request GitHub's update-branch operation **only** when an
open same-repository PR is behind main. The request pins the expected PR
head. Wait for the new checks and run the guard again. It never merges,
approves or downloads PR code. Keep all required checks and merge using the
printed head SHA as a condition. Another merge can race this check and
artifacts can expire. The consumer still validates every restore and
falls back to a local build on mismatch.

## Cancel abandoned Mergify queue pushes

A Mergify draft can close while its push CI still occupies runners. Add
the following step to a `pull_request` closure job or use this preview
workflow. Set `workflow` to the filename of your queue's push CI.

```yaml
name: Retire queue pushes
on:
  pull_request:
    types: [closed]
permissions: {}
jobs:
  cancel:
    runs-on: ubuntu-24.04
    permissions:
      actions: read
      pull-requests: read
    steps:
      - uses: orimovo/scurry/cancel-queue@latest
        with:
          workflow: ci.yml
          dry-run: 'true'
```

To enable cancellation, set `dry-run: 'false'` and grant only this job
`actions: write`. Keep `pull-requests: read` for a final check of the draft.
Keep the job free of checkouts and PR code. The action
reads the UTF-8 event and GitHub Actions metadata using the job token.
It requires a closed, unmerged Mergify bot draft targeting `main` from a
`mergify/merge-queue/` branch in the same repository. It checks the exact
workflow, repository, push actor, branch and SHA on both the listing and
a fresh run lookup. Only active first attempts created by the close time
qualify. Immediately before cancellation it rechecks the PR number, head,
base, author, draft status and exact closure time to skip stale events.
Scurry skips reruns and stops on an incomplete listing or more than five
matches. These checks and cancellation are separate requests. If GitHub
reports a conflict because the run has finished, Scurry stops without
retrying or forcing cancellation.

## Optional cleanup after CI

Add this file as `.github/workflows/cleanup.yml` on your default branch.
Replace `CI` with your workflow's display name, `ci.yml` with its filename
and `tests` with your Scurry group. The preview lists the selected artifact
IDs and byte count in the log and reports totals in the job summary.

```yaml
name: Clean up Scurry
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions: {}
jobs:
  cleanup:
    permissions:
      actions: read
    uses: orimovo/scurry/.github/workflows/cleanup.yml@v0.3.0-beta.7
    with:
      groups: 'ci.yml: tests'
      dry-run: true
```

To enable deletion, set `dry-run: false` and change the job permission to
`actions: write`. Grant it only to cleanup. Scurry reads GitHub metadata
without checking out the caller, executing PR code or downloading artifacts.
It waits for all jobs in a workflow to finish so consumers can share files.
Only successful same-repository push, PR, merge group and manual runs
qualify for transfer cleanup. Failed runs retain files for retries until
expiry. After successful cleanup, rerun all jobs together.

- `groups` selects each group's bundle and worker results. Use space-separated
  names and one line per workflow, e.g. `ci.yml: linux-host macos-host`.
- `artifacts` uses the same format for additional temporary names, e.g.
  `ci.yml: compiler-{n} tool-{sha}`. Names match exactly. The only
  placeholders are decimal digits (`{n}`) and 40 lowercase hex digits
  (`{sha}`). Only list disposable files. Timing summaries ending in
  `-timings` and Preflight builds are excluded from these rules.
- For Preflight, add its display name to `workflows`, set
  `preflight-workflow: prebuild.yml` and grant `pull-requests: read`.
  To clean up on closure too, include the display name of your existing
  `pull_request` closed-event workflow and set `closed-workflow` to its
  filename. Scurry keeps successful builds for open PR heads and retires
  superseded, failed or closed PR builds on that branch. Normal artifact
  expiry is the fallback. This job never clears Actions caches.
- For merged reuse, include main CI in `workflows` and set
  `merged-workflow: ci.yml` alongside `preflight-workflow`. Successful
  merged builds survive PR closure until the corresponding main workflow
  succeeds. Failed or skipped main runs leave them to expire.
