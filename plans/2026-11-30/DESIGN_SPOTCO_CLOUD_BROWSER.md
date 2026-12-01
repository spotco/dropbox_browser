# Design: SpotcoCloudBrowser — multi-backend storage and media

Date: 2026-11-30
Status: Owner-approved product direction; implementation not started.
Initial target: Dropbox + Google Drive (GDrive) + local filesystem.
Companion: [Implementation checklist](PLAN_SPOTCO_CLOUD_BROWSER.md).

## Goal and scope

Evolve the existing Dropbox Browser into SpotcoCloudBrowser: one file, sync and
media application with interchangeable storage backends. Dropbox remains the
default; Google Drive is the first additional cloud backend. Local is a
first-class selectable backend and the only implicit read fallback. Design
for more backends, accounts and roots without provider-specific UI branches.
Keep the existing repo/package/entry points and configuration compatibility;
the new product name does not authorize a repo rename or broad cosmetic churn.

Preserve current features and performance: client-rendered virtualized browse,
recursive search, folder status and metadata, previews/downloads, thumbnail
and hover previews, music/video libraries, saved and active playlists, Recent,
metadata/artwork/waveforms, video probing, range seeking, HLS and subtitles,
Media Session/audio lifecycle, Photo Map, diagnostics and copy-only sync.
No new upload UI, deletion, automatic reconciliation or dependency expansion.

## Confirmed product decisions

- File browser is a merged union of configured backends, with an Active
  backend only filter. Keep the active folder at the same canonical path when
  switching backends. Other cloud-only entries remain visible for comparison
  and explicit sync, but are not playable/openable via the active view.
- Configurable top-bar Backend dropdown; Dropbox default, GDrive when
  configured, local selectable, future configured backends appear automatically.
  Selection applies to file browsing, metadata preference, media libraries,
  file search, Photo Map, thumbnails and streaming. It is per client/tab,
  never a mutable process-global remote.
- Ordinary reads prefer the selected backend, then Local if present, otherwise
  unavailable. No automatic fallback to another cloud. Label actual source,
  including local fallback, and do not override an available primary copy
  because local looks newer. Local-only selection has no second fallback.
- Shared portable playlists resolve canonical paths against the selected
  backend, then Local; skip unavailable tracks (bounded traversal, report if
  none playable). On backend switch, finish the current track/video from its
  original source; next newly selected/advanced item resolves using new
  selection. Pause, resume, seek, probe, HLS restart, subtitle and metadata
  requests for the current item remain pinned to its resolved source.
- Sync allows any backend to any other writable backend; per-destination write
  gates remain explicit and default off. Name/type/size matching is retained
  for normal sync/status, not cryptographic content equality.
- Independent hierarchy caches use the same schema; derived media artifacts
  may be shared only when content identity is established.
- Playlist sync storage is independently configurable, defaults to Dropbox,
  falls back locally when unavailable. Explicit push/pull, not auto-sync.
- Indexing is demand-driven for the current folder and descendants; cancel
  abandoned jobs/processes on navigation and retain valid completed progress.
  No startup or idle full-backend crawls.

## Current architecture and approach

Baseline examined: [a480283](https://github.com/spotco/dropbox_browser/tree/a48028309ba69942463b9ee58f97376ff58df699).
See [architecture](../../docs/architecture.md), [sync](../../docs/sync-and-rclone.md),
[workers](../../docs/background-workers.md), [media caches](../../docs/media-caches.md),
[Windows names](../../docs/windows-name-matching.md) and
[playlist sync](../2026-11-15/PLAN_MEDIA_PLAYLIST_SYNC.md).

RcloneClient already takes arbitrary targets and supports lsjson, stat, cat,
copyto, rcat, mkdir and cancellation. The main coupling is DropboxBrowser's
single remote/local pair in services.py, foldercache* and folderdiff,
handlers.py route and row serialization, syncjobs/syncstate, and browse JS.
Generalize these boundaries; reuse the existing byte-range, FFmpeg, media
controllers, scheduling and test infrastructure. Preserve old behavior for
existing single-remote configurations except deliberate UX decisions here.

## Backend registry and request contract

Proposed configuration shape (illustrative field names; finalize during
implementation):

```json
{
  "DefaultBackend": "dropbox",
  "Backends": {
    "local": {"Type": "local", "Root": "./DropboxLocal"},
    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
    "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"}
  },
  "PlaylistSyncBackend": "dropbox"
}
```

Stable backend IDs identify configured instances, not provider brands.
Explicitly register roots; do not expose every rclone remote or accept arbitrary
remote names/roots from a request. Support one configured root per backend.
Adapt legacy DropboxFolder, --local-root, --remote and RCloneConfig without
breaking existing launches; preserve default Dropbox if configured, define
explicit behavior if not configured. Use one generic rclone adapter and a
local adapter; isolate capabilities (read/write, ranges, empty directories,
hash algorithms, encoding, path limits, server-side copy, etc.). No UI
conditionals for particular brands beyond optional labels/icons.

Represent logical path, configured backend ID, exact resolved backend path
(or provider object identity where supported), source version and capabilities.
All request URLs and operation records capture backend explicitly, including
internal FFmpeg URLs, retries, HEAD/range requests, async poll IDs and jobs.
Example: /?backend=gdrive&path=Music and /file?backend=gdrive&path=Music/song.mp3.
Separate requested primary backend from resolved source; strict source reads
must not re-resolve fallback midway through a stream. Legacy URLs without
backend retain old default semantics. Unknown IDs are errors; no untrusted
raw rclone targets. Use backend/root/version identity in all state/cache keys.

## Canonical dropbox_browser path

This is the common logical filesystem namespace implemented equally by each
backend. It is not a Dropbox physical path or a normalized matching key.
Root-relative Unicode segments separated by '/', no absolute roots, drive
prefixes or traversal segments; preserve spelling and case. A backend maps
its configured root plus canonical segments to exact provider paths. A stable
canonical spelling must not change when the selector changes. A reversible
escaping convention for reserved characters/segments is required where needed;
a literal slash must never become a hierarchy separator, a literal backslash
must not silently become '/', and percent-encoded names must decode only once
at the HTTP boundary. Audit clean_rel_path and safe_join_local, including
symlink escape and Windows absolute/drive path hazards.

Keep distinct:
- CanonicalPath: lossless portable identity, case-preserving.
- PathComparisonKey: existing Unicode NFKC + casefold and legacy Windows
  matching heuristics, used to find candidates, not as identity.
- BackendPath/ID: exact object spelling and provider identity used for I/O.

Retain current Windows-safe variants, fullwidth replacements, rclone literal
escape marker (U+201B), private-use replacements and legacy colon-to-underscore
matching. Prefer exact spelling; match other variants only if unambiguous.
Do not collapse literal ASCII/fullwidth variants, compatibility characters,
normalization or case collisions within one backend. Detect exact duplicate
Drive siblings and file/folder collisions; mark ambiguous, do not silently
pick, merge, rename, deduplicate or overwrite. Use actual resolved local path,
not reconstructed impossible Windows filename. Provide deterministic canonical
mapping independent of active selection; test legacy playlist/link migration.
Where a path cannot be represented faithfully, report unsupported and block
unsafe copies; do not truncate or rename existing content silently.

### Provider compatibility research and initial scope

References (verify against the repository's pinned rclone version in tests):
- [Rclone overview: encoding and backend matrix](https://rclone.org/overview/)
- [Dropbox backend](https://rclone.org/dropbox/)
- [Google Drive backend](https://rclone.org/drive/)
- [Local backend](https://rclone.org/local/)

Dropbox is case-insensitive; Drive allows case-distinct and even duplicate
names; local filesystems vary by OS. Rclone encodes reserved characters using
Unicode replacements and escapes, with backend-specific defaults; raw
filesystem names are not necessarily equivalent to rclone-visible names.
Support existing complex Dropbox names (Unicode, emoji, punctuation, legacy
Windows translations) rather than limiting all names to ASCII/Windows-safe
characters. Use rclone's encoding where possible; do not double-encode.
Drive native Docs/Sheets/Slides and shortcuts are outside the initial portable
binary filesystem (use scoped skip_gdocs/skip_shortcuts settings); local
symlinks are not followed outside roots. Treat unsupported objects explicitly.
Support empty folders where representable, preserving existing copy-only
behavior; future object stores may not represent them. Account for provider
and OS segment/path length, reserved Windows names, trailing spaces/dots,
case/normalization differences and invalid UTF-8; document/test boundaries.
Do not impose every possible future backend's lowest common denominator.
The exact reversible codec, provider limits and legacy migration are technical
deliverables, not claims of verified live round trips.

## Browse and sync UX

Top bar: Backend selector, refresh and independent To Local / To Dropbox /
To GDrive destination gates. Show common gates inline for small backend
counts; overflow into a labeled Sync menu and collapse appropriately on
mobile. Registry order is stable; arbitrary counts and keyboard/touch support.
No write gate is enabled merely by selecting a read backend.

Rows represent the merged logical path. Prefer active metadata; if absent,
use local metadata where present, otherwise show clearly attributed comparison
metadata (not a playable source). Active-only filter means confirmed presence
on selected backend, not local fallback. Preserve folder navigation and
virtualization, resizable columns, sort/filter, history, scroll and in-place
refresh. Scope history/settings/cache by canonical path and backend as needed.

Status column: compact stable-order replica strip (L/D/G or configured
abbreviations) with equality groups A/B/C (color is secondary), missing dash,
pending/unknown/error and ambiguity/type conflict states. E.g. A A B means
local and Dropbox match; GDrive differs. All equal may use checkmarks.
For many backends, aggregate counts and expand/tap for exact breakdown.
Details show provider label, presence, size/date, freshness and comparison
policy. Folder groups are recursive subtree matches, not just folder presence;
do not report full equality until complete. Known differences may show early.
Distinguish missing from unknown, stale, offline, error, unsupported and
ambiguous. Generalize status filters and sort; no cloud-specific enum required.
Name/type/size equality is deliberately weak and must not drive artifact reuse.

Sync column: compact common action plus source/destination menu; choose an
existing unambiguous source (any backend, including inactive cloud) and one
or more enabled writable targets. No self-copy. Skip matching targets;
copy missing or differing files, explicit overwrite direction, block type
conflicts/ambiguous paths, resolve unknown before planning writes. Never delete
destination-only files. Folder/batch confirmation retains current recursive
planning and revalidation, bounded concurrency, progress, retry/cancellation
and single-file priority; plan binds exact source, destination IDs/roots,
canonical paths and gates. Independent target jobs read the original source,
not each other's result; report per-target success/failure and continue
independent jobs. Never substitute a local source for explicit sync.
Cross-cloud copies may transit server without full intermediate disk staging;
verify copyto/rcat overwrite and encoding behavior, provider throttling and
no implicit skip of intended differing copies. Invalidate affected target
listings, ancestors, comparison snapshots and artifact aliases after writes.
Preserve local-only reviewable delete-script safety; no executable deletion.

## Hierarchy, scheduling and artifact identity

Normalize listing records per backend: canonical path mapping, exact provider
name/path/ID, type, size, mtime, optional typed hashes/version, listing
completeness/freshness, capabilities. Separate hierarchy discovery/aggregation
from comparison. Cache namespaces by backend instance, root/config/encoding
fingerprint and schema version; same record format. Comparisons consume
versioned snapshots and use matching groups, not N-squared remote scans.
Failures never become empty directories; partial data stays partial.
Existing cache TTLs, refresh semantics, atomic writes and generation guards
remain, with migration or safe versioned rebuild of disposable records.

Demand owners: browser current folder/subtree, explicit media library,
recursive search, Photo Map, and confirmed sync. Active reads/navigation
highest priority; visible comparisons then recursive metadata. One bounded
global worker budget, not N workers per backend. Coalesce shared work,
cancel/kill queued and running abandoned listings when last owner leaves,
retain completed direct listings/child records, resume missing work when
returning. A navigation must not cancel another client's demand, active
playback or explicit sync. Release disconnected/stale owners with bounded
leases; suppress stale UI responses and stale writes.

Media artifacts: separate logical path, backend source version, strong
content ID and artifact key (content ID + generator version/settings).
Only share when common verified hash or sufficiently verified transfer
provenance establishes equality of exact source/destination versions; do
not infer equality from name, size, date or unlike hash algorithms (Dropbox
content hash differs from Drive hashes). Invalidate alias on version change
or uncertain freshness. No full-library hashing/download just to dedupe.
If identity is unknown, generate backend-version-scoped artifacts safely.
Use one shared store for thumbnails, posters, probes, subtitles, headers,
Photo Map GPS metadata, waveforms and artwork as appropriate to existing
server/browser lifetimes. Preserve bounds/TTL/atomic writes/coalescing.
Do not share live HLS sessions; pin their source. Stage cache migrations
after identity correctness; never reuse old ambiguous keys.

## Read resolution and media lifecycle

Use one resolver with explicit policy: active source if available; otherwise
local if an unambiguous match exists; otherwise unavailable. A failed or
unreachable primary can allow local fallback but status remains unknown/error,
not missing. Resolve before opening a stream; once resolved, retain actual
backend/source version for range reads, artwork, thumbnails, probes, subtitles,
Photo Map and retries. Never splice different file versions into one stream.
Browser UI labels fallback; other cloud-only rows remain syncable but have no
ordinary read action. No fallback for strict explicit sync or provider status.
Media/search discovery uses active hierarchy with local fallback for missing
paths (avoid pulling inactive cloud results into playback); dedupe by canonical
identity. Preserve explicit library/search roots and cancel stale work.
Current media continues across selection changes, including seeks, pause/resume,
HLS restart and Media Session controls; next item resolves afresh. Recent
records include actual backend and canonical path while shared settings remain.

## Playlists and offline state

Keep separate shared music/video stores, portable canonical paths and
backward-compatible import of existing Dropbox-prefixed JSON/M3U paths.
Version format if needed, retain existing Settings and active playlist reload
semantics; do not lose distinct Unicode names or user edits. Configured
PlaylistSyncBackend (default Dropbox) is independent of active media backend;
keep per-player existing sync paths and test overrides.

Pull reads designated backend, or local fallback if unavailable/missing and
a valid local JSON exists; show actual source, validate and summarize before
the existing confirmation; never treat network failure as empty collection.
Push writes confirmed export to local and then the designated backend via
explicit existing sync mechanism. On remote failure, local success is
"saved locally / remote not synced"; never claim remote success. If remote
state cannot be read, do not blindly overwrite unknown data: permit explicit
local-only save, retain unsynced status. Reconnect does not auto-push or
auto-pull; explicit confirmation remains required, warn before replacing
unsynced local edits. Preserve the existing active playlist update behavior
and separate music/video paths; no general upload endpoint.

## Engineering guardrails and acceptance

- Existing stdlib/runtime/bootstrap requirements and vendored assets stay.
- No global mutable backend, provider-name UI branches, destructive sync,
  silent collision resolution, automatic cross-cloud fallback or full scans.
- Existing default single-Dropbox installs, URLs, saved state and all supported
  features remain functional; preserve the in-flight iOS audio lifecycle work
  (do not overwrite uncommitted user/agent changes).
- Add fake-rclone multi-provider fixtures including a fourth fictional
  backend, independent clients, errors, collisions and same-size different
  bytes. Verify all six directions for Local/Dropbox/GDrive.
- Full Python, JS and Playwright regression plus focused live sandbox
  Dropbox/GDrive/Windows round-trip, range/seek and transfer checks. Use
  dedicated nonproduction roots and credentials, never production playlists
  or destructive cleanup. Physical iOS checks where available; report
  NOT EVALUATED if unavailable. No claim of live validation at design time.
- Update source docs/AGENTS runtime contracts after implementation; plans
  are design/roadmap, not current runtime behavior or agent dispatch.
