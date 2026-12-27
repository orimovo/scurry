# Node test runner

Call the packaged Scurry workflow with `config-file: examples/node/scurry.yml` and `group: node`. Use Node 22 or later. The example needs no packages.

Scurry assigns each `*.test.mjs` file directly under `examples/node/tests` as one task. Each worker launches the built-in Node test runner once per assigned file and reports elapsed seconds including process startup. A failure, an empty suite, a skip or a TODO fails the task. Coverage and timing are per file.

Each job checks out the same revision, so the cached payload only contains the file inventory. Include source and runtime versions in the runnable cache key if caching is enabled. To move the tests, edit the directory URL in `adapter.mjs` and keep the checkout-relative script paths in `scurry.yml` aligned.
