# Image/video thumbnails and media caches

The browse table, hover preview, Photo Map, and durable `/preview` page use
generated media artifacts. These are separate from ordinary file streaming:
`/file` and `/download` still stream source bytes directly.

## Image thumbnails

`dropbox_browser/thumbnails.py` uses ImageMagick to generate square PNG posters
for these image extensions:

`.apng`, `.avif`, `.bmp`, `.gif`, `.ico`, `.jpeg`, `.jpg`, `.png`, `.svg`, and
`.webp`.

`GET /thumbnail?path=&source=remote|local` (and `GET/HEAD /thumbnail?backend=<id>&path=&path_schema=2`) resolves a source through the shared read resolver, validates backend readability and any `pinned_backend`/`pinned_version` constraints, and returns a cached PNG.

## Phase 6 shared derived artifact identity

`dropbox_browser/artifact_identity.py` provides `ArtifactIdentityStore` (bounded LRU, thread-safe, persisted atomically under `Cache/artifact_identity_v1.json`) to separate logical paths, exact backend/root/config/version aliases (`BackendVersionRef`), strong typed content identity (`ContentIdentity`), and derived artifact keys:

- **Shared only when proven**: Two backends share a `content_id` ONLY when both present a verified matching digest for the **same** hash algorithm (`hash:<alg>:<digest>`, never matching unlike algorithms such as Dropbox vs MD5/SHA-256) OR when verified copy provenance from an explicit transfer links the exact source version to the exact post-write destination version (`prov:<digest>`). Name, size, and modification time alone NEVER establish content equality.
- **Fail-closed unknown isolation**: When `content_id` is unknown or uncertain, every multi-backend cache falls back to `(resolved_backend_id, backend_fingerprint, source_version)` so same-size differing bytes across backends never collide. Legacy unparameterized `?source=remote`/`?source=local` requests preserve legacy cache keys.
- **Migrated caches**:
  - Image thumbnails (`thumbnails.py`) and video thumbnails (`video_thumbnails.py`) key by `(content_id, generator params)` when `content_id` is verified.
  - Video probe, subtitle, subtitle window manifest, and header disk caches (`video.py`) key by `cid:<content_id>` when verified. Active HLS sessions remain strictly isolated and pinned to their resolved source.
  - Photo Map metadata (`photo_map_cache.py`, `/photo-map/endpoints/cache`) validates and stores shared GPS/capture metadata under `Cache/PhotoMap/by_content/` for verified `content_id`s, projecting onto other backends on `GET`.
  - `GET/HEAD /file` emits `X-Content-Identity` when verified; the browser waveform cache (`waveform/cache-key.js`) uses `music-waveform-v2:cid:<content_id>` when present and backend/version-scoped v1 keys otherwise.
- **Invalidation**: Sync overwrites (`_record_copy_provenance`), `POST /local-file`, and manual `/refresh-cache` (`invalidate_direct_children` / `invalidate_tree`) purge stale aliases immediately while preserving freshly recorded copy provenance. No full-tree hashing or background downloads are performed.

`GET/HEAD /video/endpoints/thumbnail?backend=<id>&path=&path_schema=2` resolves identically: local-resolved sources invoke FFmpeg directly with `file:<path>` and `-protocol_whitelist file` (stat-bracketed before cache writes), while cloud-resolved sources read through loopback `/file` pinned to `(backend, pinned_backend, pinned_version, strict=1)`.

The cache is under `ThumbnailCache/<hash-prefix>/<hash-prefix>/`. Generation
uses a temporary input/output file under `Temp/`, writes atomically, coalesces
concurrent requests for the same key, and rejects unsupported or oversized
inputs. `HEAD` is supported for the generated response.

Image thumbnails require `ThumbnailEnabled: true` and the vendored
a discoverable `magick` (from `.tools/` after `setup_exe`); the feature is unavailable when that executable is
missing.

## Video thumbnails

`dropbox_browser/video_thumbnails.py` uses FFmpeg to generate square JPEG
posters for `.avi`, `.m2ts`, `.m4v`, `.mkv`, `.mov`, `.mp4`, `.ts`, `.webm`, and
`.wmv`.

`GET /video/endpoints/thumbnail?path=&source=remote|local` returns a cached
poster. It seeks to one second and falls back to a short seek from the end for
very short media. The cache key includes source identity, frame position,
thumbnailer version, and size. Remote generation feeds FFmpeg through the
server's loopback `/file` route; it does not download a permanent source file.

Video poster settings are `VideoThumbnailEnabled`, `VideoThumbnailSize`,
`VideoThumbnailMaxInputBytes`, and `VideoThumbnailTimeoutSeconds`. Posters are
stored under `ThumbnailCache/video/<hash-prefix>/<hash-prefix>/` and are
independent of Photo Map state.

## Video disk caches

`video.py` uses `videocache.DiskCacheStore`, a manifest-backed filesystem cache
with per-entry TTL and oldest-accessed byte-cap eviction, for:

| Cache | Runtime directory | Contents |
| --- | --- | --- |
| Probe | `Temp/probe_cache/` | Complete FFprobe stream/duration/compatibility payloads. |
| Subtitle | `Temp/subtitle_cache/` | Extracted full and windowed WebVTT plus manifests. |
| Header | `Temp/video_header_cache/` | Bounded remote header bytes used to accelerate probing. |

Probe and subtitle cache keys include the remote path and source identity; an
incomplete probe payload is not retained as a successful cache result. Expired
or missing files are pruned on read/startup. The default TTLs and caps are in
[Configuration](configuration.md).

`POST /video/endpoints/cache/clear` clears these three disk caches and returns a
JSON `cleared` map. It does not stop active HLS sessions, clear folder/listing
caches, clear Photo Map records, or remove generated posters.

## Preview route

`GET/HEAD /preview?path=&source=remote` serves a durable HTML page for a
supported remote image or video. It chooses the image or video poster endpoint
from the extension and always retains a Download Original link. Video playback
uses the same compatibility HLS session flow as the Photo Map overlay and
cleans up sessions on close/unload.

## Observability and tests

Thumbnail generation records worker-trace events for cache hits, unsupported
formats, oversized inputs, failures, and timeouts. Video session/cache details
are available in `Temp/video_debug.jsonl` when `LogVideoDebug` is enabled.

Focused checks:

```powershell
python -m tests.run thumbnails -v
python -m tests.run video-thumbnails -v
python -m tests.run video -v
```
