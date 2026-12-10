# Phase 2 Multi-Backend Hierarchy Benchmark (2026-12-10)

Repeatable synthetic benchmark executed on Windows (`feature/spotco-cloud-browser`)
via:

```bat
run\win\run_python.bat unittest tests.test_phase2_hierarchy.Phase2MultiBackendRuntimeTests.test_phase2_benchmark_2_3_4_backends -v
```

## Fixture

- Tree shape: 1 root + 4 child folders, 3 files per child folder (5 directories,
  12 files per backend).
- Backends:
  - **2 backends**: `local` + `dropbox` (1 cloud)
  - **3 backends**: `local` + `dropbox` + `gdrive` (2 clouds)
  - **4 backends**: `local` + `dropbox` + `gdrive` + `archive` (3 clouds)
- Global worker budget: `workers=2` (one shared `FolderCacheManager` pool across
  all configured backends; zero provider-specific manager clones).
- Cold runs start with clean disposable `Cache/FolderInfo` and `Cache/ListingCache`.

## Measured Results

| Configuration | Cold total (ms) | Cold `rclone lsjson` calls | Warm browse (ms) | Warm extra `rclone` calls | Peak global concurrency | Worker limit | Pure comparison (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 backends (`local`, `dropbox`) | 73.5 | 5 | 4.9 | 0 | 2 | 2 | 1.66 |
| 3 backends (`local`, `dropbox`, `gdrive`) | 118.9 | 10 | 3.9 | 0 | 2 | 2 | 1.75 |
| 4 backends (`local`, `dropbox`, `gdrive`, `archive`) | 144.9 | 15 | 4.2 | 0 | 2 | 2 | 1.54 |

## Key Invariants Verified

- **Linear listing cost, zero all-pairs scans**: exact `5 * (cloud_backends)` cold
  `lsjson` calls (0 `rclone` calls for `local`), and `0` extra `rclone` calls on
  warm browse snapshots.
- **Globally bounded concurrency**: `peak_global_concurrency == 2 <= worker_limit`
  across 2, 3, and 4 backends.
- **Pure comparison cost**: ~1.5–1.8 ms for merged union + equality-group
  computation over cached snapshots with zero network I/O.
- **Cancel/resume & no startup crawl**: verified in
  `test_four_backend_http_browse_poll_active_only_and_no_startup_crawl`,
  `test_globally_bounded_concurrency_and_overlapping_clients_cancel_resume`, and
  `test_active_navigation_priority_preempts_background_comparison_in_shared_queue`.
- **Honest scope note**: Real-provider live-media startup/seek latency and
  physical iOS checks remain `NOT-EVALUATED`.
