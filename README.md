# Scurry

A GitHub Action that starts test workers while a producer builds, balances work by recorded duration and verifies every assigned result. Runs on standard GitHub-hosted Ubuntu runners without an external scheduler. No Scurry installation required.

## Use the packaged workflow

Add this to your project's GitHub Actions workflow and commit a config like the one below. The example pins the workflow to a tested revision.

```yaml
on: [push, pull_request]
permissions:
  actions: read
  contents: read
jobs:
  test:
    uses: orimovo/scurry/.github/workflows/run.yml@e4202972c62edc17f22ee60cdc49f6053f7a874f
    with:
      config-file: scurry.yml
```

Alternatively, replace the config-file input with `config: |` and indent the same YAML underneath. The packaged workflow reads the worker count in a small initial job. Then the producer and workers start together. For the fastest startup define your own static matrix and use the composite action directly.

See [the runnable example](.github/workflows/test.yml) for a two-worker smoke test. Replace `uses: ./` with `uses: orimovo/scurry@<commit>` in your project. Grant the workflow `contents: read` and `actions: read`. Check out the same candidate in every job. Give each suite a distinct group.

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

For other languages set `adapter: command`. Build writes a payload to `$SCURRY_ARCHIVE`. The discover command writes a JSON object keyed by unique active test ID to `$SCURRY_INVENTORY`. Execute reads the array at `$SCURRY_PLAN` indexed by `$SCURRY_INDEX`, runs those tests, exits nonzero on failure and writes a JSON map of successful IDs to seconds to `$SCURRY_RESULT`. See the smoke workflow.

## Caching

The producer accepts `cache-mode` and `cache-key`. Default off. Seed builds cold and saves, require demands an exact hit, auto restores or builds. Use a unique key for all build inputs including the candidate tree, compiler, OS, target, feature set, paths and catalogue. Set tools-key and tools-path for a separate layer restored before prepare. The producer saves those paths after prepare. Include the tool versions and dependency lock digest in the key. Make prepare check the restored tools and install missing ones. Keep secrets and executable code from untrusted sources out of caches. Never trust a cache from an untrusted producer. Test results are always recomputed.

This experimental version uses fixed assignments per run. A failed worker fails the run. Treat config as executable repository code and never run untrusted branches under privileged triggers. Requires Python 3, Ruby for YAML and the GitHub CLI, all provided on standard Ubuntu runners.
