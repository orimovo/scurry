# Python unittest

Call the packaged Scurry workflow with `config-file: examples/python/scurry.yml` and `group: python`. Use Python 3.11 or later. The example needs no packages.

The producer discovers the cases in `examples/python/tests`. A worker loads only its assigned test IDs, runs them together with unittest and reports successful cases in seconds. Skips and expected failures do not count as passes. Each job checks out the same revision, so the cached payload only contains the inventory. Include source and runtime versions in the runnable cache key if caching is enabled.

To use a different tests directory, edit the `tests` path in `adapter.py`. Keep the checkout-relative paths in `scurry.yml` aligned with the location of the adapter. Keep tests sharing process-wide fixtures on one worker if they cannot run independently.
