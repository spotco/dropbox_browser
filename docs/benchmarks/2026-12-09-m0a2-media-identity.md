# M0a.2 media identity listings

Date: 2026-12-09
Branch: `feature/spotco-cloud-browser`
Start: `7583b98461cd81e8db32358edd17659c1dd44828`

These are in-process fake-rclone samples, not live Dropbox player startup.
The fixture is `Albums/Live Set/clip.mp4`, two byte ranges on `GET /file`.
Each sample is one process. Wall time moves with process warmup; the call
list is the stable comparison.

## Before

Each range walked every ancestor and statted the file.

| Range | Elapsed | Calls |
| --- | --- | --- |
| bytes 0–3 | 66.92 ms | `lsjson` `dropbox:`, `lsjson` `dropbox:Albums`, `lsjson` `dropbox:Albums/Live Set`, `stat`, `cat` |
| bytes 4–7 | 1.38 ms | the same three `lsjson` calls, `stat`, `cat` |

Ten rclone calls for two ranges.

## After

The first range lists each ancestor once and stores those listings. The
sibling row already carries `Size`, so the read does not stat. The second
range uses the listing cache.

| Range | Elapsed | Calls |
| --- | --- | --- |
| bytes 0–3 | 56.87 ms | `lsjson` `dropbox:`, `lsjson` `dropbox:Albums`, `lsjson` `dropbox:Albums/Live Set`, `cat` |
| bytes 4–7 | 21.32 ms | `cat` |

Five rclone calls. `live_identity_listings` was 3 and
`cached_identity_listings` was 3. The second range's higher wall time is this
sample's HTTP cost, not another ancestor walk.

`tests/test_m0a2_identity.py` locks the call shape: the second range adds no
`lsjson`, and no call uses `--stat`.

## 2026-12-10 M0a.2 lifecycle consolidation comparison

Measured on ASUS (Windows 11, native `.tools\windows-x64\python\python.exe`, fake-rclone fixture: depth 2, width 3, plus 12-file folder):

| Metric | M0 Baseline (`2026-12-01`) | M0a.2 Consolidated (`2026-12-10`) |
| --- | --- | --- |
| `FolderCacheManager` per-path mutable maps | 13 dicts/sets + global `_min_page_time`/`_current_page_key` | 1 authoritative `_records` (`DirectoryRecord`) + separate `DemandTracker` |
| `dropbox_browser/foldercache.py` size | 1,502 lines (at `e52512c`) | ~950 lines |
| First root listing finished | 13.0 ms | 8.74 ms |
| Cold `lsjson` calls | 14 | 14 |
| Cold elapsed | 148.9 ms | 124.02 ms |
| Warm extra `lsjson` calls | 0 | 0 |
| Warm elapsed | 20.6 ms | 0.67 ms |
| Shutdown cancel | 2.0 ms (1 `lsjson`, no stored record) | 1.70 ms (1 `lsjson`, no stored record) |
| Repeated nested range (`clip.mp4`) | 10 calls (before `e52512c`) / 5 calls (after) | 5 calls (3 `lsjson` + 2 `cat`, 0 `--stat`) |
| Live real-Dropbox player startup/seek | NOT-EVALUATED | NOT-EVALUATED (no live remote configured in checkout) |

