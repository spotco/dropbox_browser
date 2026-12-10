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
