# Canonical paths

Date: 2026-12-01. This is the Phase 0 contract. Production still uses
`clean_rel_path`, `safe_join_local`, and `filename_compare_key`. The executable
copy of the new spelling rules is the test helper
`tests/canonical_path_contract.py`. Phase 0a.1 moves that helper behind the
existing call sites. This document does not change runtime behavior.

## Three identities

These stay distinct.

- Canonical path: lossless, case-preserving, root-relative spelling. It does
  not change when the selected backend changes.
- Comparison key: Unicode NFKC and then `casefold()` on each decoded segment.
  It finds candidates. It is not identity.
- Backend path: the exact provider object name, id, and hash used for I/O.
  Rclone encoding is applied only at this boundary.

## Grammar

A canonical path is an empty string, meaning the configured root, or one or
more segments joined by `/`. There is no leading slash, trailing slash, empty
segment, `.` segment, or `..` segment. A raw `\` is not a separator and is
rejected. A first segment that is a single ASCII letter plus `:` (`C:`) is a
drive prefix and is rejected, including a file whose whole name is `C:`. NUL
and DEL are rejected. The codec does not truncate long segments.

A segment encodes three characters and leaves every other Unicode scalar as
itself, including case, combining marks, emoji, CJK, fullwidth forms, private
use, and U+201B:

| Logical character | Canonical bytes |
| --- | --- |
| `%` | `%25` |
| `/` | `%2F` |
| `\` | `%5C` |

Decoding reverses only `%25`, `%2F`, and `%5C`, using either hex case. Any
other percent text, including `%41` and a trailing `%`, stays literal. The
result is the logical segment and must not contain a raw slash or backslash.
Encoding then decoding, and decoding then encoding, return the same text.

`Music/100%` is the two segments `Music` and `100%`, spelled `Music/100%25`.
A file whose name is the four characters `a/b` is one segment, spelled `a%2Fb`.
That spelling is not the two folders `a` and `b`.

## HTTP boundary

The query parser performs the one URL decode. `parse_qs` already does that
before `clean_rel_path` runs. The canonical value after that decode is stored
and parsed as above. It is not percent-decoded again.

A client that puts a canonical path into a query string encodes it once more
for the URL. The segment `a%2Fb` therefore appears in the raw query as
`a%252Fb`. One query decode restores `a%2Fb`.

Today `clean_rel_path` decodes again and turns `\` into `/`. Those two
differences are expected failures in `tests/test_canonical_paths.py` and are
Phase 0a.1 work.

## Root mapping

Each configured backend has one root. A canonical path is relative to that
root. The same spelling addresses the local root, the Dropbox remote root, and
the Drive remote root. The backend id is not part of the path. Legacy URLs
that omit a backend keep the current default remote.

`safe_join_local` still has to resolve the local root and reject a path that
leaves it, including a symlink that points outside. The canonical spelling is
not allowed to invent a Windows path from a remote display name. An existing
local file is opened at the path the filesystem returned.

## Matching and collisions

Exact canonical spelling wins. Comparison-key and legacy Windows matching are
used only to find a local file, and only when they produce one candidate.
Two candidates is an error: NFC and NFD together, two case variants, a file
and a folder at the same spelling, or two Drive objects with the same display
name. The contract does not pick, merge, rename, or overwrite.

The current Dropbox-to-local matcher can still choose one of several
normalization matches. That fail-closed gap is an expected failure for
Phase 0a.1. Exact spelling still wins in the current matcher when both the
exact name and a normalized variant are present.

Legacy Windows substitutions stay candidate rules, not spelling rules: a
remote ASCII `?` may match one local fullwidth `？`, a remote `:` may match
`_`, a private-use character may stand in for a Windows-invalid character, and
rclone's U+201B marker may prefix a literal fullwidth character in a Windows
name. U+201B is an ordinary character in a canonical segment. It is not decoded
when the name came from Dropbox.

## Legacy URLs and playlists

A path already stored by today's `clean_rel_path` is slash-separated and
already percent-decoded, with backslashes folded. Its canonical spelling
encodes each of those segments. `Music/100%` becomes `Music/100%25`. A literal
slash that the old decoder already turned into a folder boundary cannot be
recovered, so migration does not invent one.

Playlist JSON stores `rel_path`, `stream_path`, and `remote_path`. Migration
uses the relative path. A leading `remote:` label, such as `dropbox:`, is
removed, and the legacy backslash fold is applied before segment encoding.
Saved playlist files stay path-only. No file is renamed by this migration.

## Provider constraints

Pinned tool: rclone v1.74.1 from `.tools/windows-x64/rclone.exe`. The ASUS
config has `dropbox` (type `dropbox`) and `gdrive` (type `drive`), with no
encoding, `skip_gdocs`, or `skip_shortcuts` override. Account identifiers are
not recorded here. These were read-only probes. Nothing was written to either
cloud.

Documented rclone defaults, from that binary's help:

| Backend | Encoding default | Case | Duplicate names | Hashes | Empty directories |
| --- | --- | --- | --- | --- | --- |
| Dropbox | `Slash,BackSlash,Del,RightSpace,InvalidUtf8,Dot` | insensitive | feature false | `dropbox` | yes |
| Drive | `InvalidUtf8` | sensitive | feature true | `md5`, `sha1`, `sha256` | yes |
| Local Windows | `Slash,LtGt,DoubleQuote,Colon,Question,Asterisk,Pipe,BackSlash,Ctl,RightSpace,RightPeriod,InvalidUtf8,Dot` | Windows matching | one name per directory | filesystem | yes |

Observed on 2026-12-01, distinct from the documentation:

- Dropbox root listing: 24 direct children, no case-insensitive duplicate
  names, and a `dropbox` hash on the 3 files. Deeper encoding samples were
  not listed.
- Drive root listing: 142 direct children, 7 directories and 135 files.
  Five display names occurred more than once. `md5`, `sha1`, and `sha256`
  were present. No `application/vnd.google-apps` item and no shortcut flag
  appeared in that root. Subfolders were not scanned.
- Windows temp directory on this machine, created and deleted through
  Python: NFC U+00E9 and NFD `e` plus U+0301 both survived as distinct names.
  Fullwidth `１` and ASCII `1` both survived. Emoji, CJK, U+201B, `%`,
  private use U+E000, and the `ﬁ` ligature survived unchanged. `CON` was
  created and listed back as `CON` by this Python path API. A trailing space
  and a trailing dot were not preserved; both ended up as `trail` with no
  trailing character. `:`, `*`, `?`, `"`, `|`, `<`, and `>` were rejected by
  the operating system.

The app must not apply rclone's replacements before calling rclone. That would
double-encode. Dropbox Paper and other exportable Dropbox files, Drive native
Docs, Sheets, and Slides, and Drive shortcuts are outside the portable byte
filesystem. They are reported as unsupported and are not renamed or exported
silently. Local symlinks are not followed outside the configured root. A copy
that cannot keep the canonical spelling, including a Windows-impossible name,
is blocked rather than truncated or renamed.

## What stays current behavior

`clean_rel_path` still unquotes, folds backslashes, drops `.` and empty
segments, and rejects `..`. The tests that describe that behavior remain
green. The tests that require the contract above, where production differs,
are expected failures until Phase 0a.1.
