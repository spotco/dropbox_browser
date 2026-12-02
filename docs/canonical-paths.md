# Canonical paths

Date: 2026-12-01. This is the production contract. The codec, HTTP ingress,
legacy migration, and rclone/local boundaries below are implemented in
`dropbox_browser/paths.py` and `dropbox_browser/windows_names.py`. Callers
use this spelling. There is one codec.

## Three identities

These stay distinct.

1. **Canonical path** (`str`). Lossless, case-preserving, root-relative
   spelling. It does not change when the selected backend changes. Root is
   `""`. A non-root path is one or more encoded segments joined by `/`.
2. **Comparison key** (`tuple[str, ...]`). Unicode NFKC, then `casefold()`,
   for each decoded logical segment. `comparison_key` and
   `filename_compare_key` find candidates. A key is not identity.
3. **Physical source** (`PhysicalSource`). One canonical path bound to a
   backend. The fields are `canonical_path`, `backend` (`"local"` or
   `"remote"`), `logical_segments`, `physical_path` (`Path` for local, the
   exact `remote:path` string for remote, or `None` when there is no
   lossless target), and `status`.

`status` is `exact`, `compatibility`, `missing`, `ambiguous`, or
`unsupported`. Sibling matching returns ambiguity in a
`SiblingMatchResult`. `match_dropbox_names_to_local_names` and
`resolve_local_source` raise `AmbiguousPathError` instead of picking a row.
`resolve_legacy_local_name` returns `missing` or `ambiguous` and does not
raise for those two outcomes.

## Grammar

A canonical path rejects a leading `/`, a trailing `/`, an empty segment
(`//`), a `.` segment, a `..` segment, and any raw `\`. The first segment is
rejected when it is exactly two characters, an ASCII letter plus `:` (`C:`
or `c:`). That is the whole drive prefix, including a file whose entire name
is `C:`.

`C:foo` is not a drive prefix. It is one legal canonical segment. So is
`track: live` and `Music/C:`. Colons are ordinary characters in canonical
spelling because Dropbox names may contain them. They are rejected only at
the native Windows boundary, where any `:` is drive-relative syntax or an
alternate data stream (`foo:ads`).

The codec does not trim whitespace and does not truncate long segments.
`Music/song.mp3 ` stays a trailing-space segment. NUL (`U+0000`), DEL
(`U+007F`), and UTF-16 surrogates (`U+D800`..`U+DFFF`) are rejected by both
encode and decode.

## One canonical spelling

A logical segment encodes only three characters. Every other Unicode scalar
is copied unchanged, including case, combining marks, emoji, CJK, fullwidth
forms, private use, and `U+201B`.

| Logical character | Canonical text |
| --- | --- |
| `%` | `%25` |
| `/` | `%2F` |
| `\` | `%5C` |

The hex digits are uppercase. That is the only spelling.

`decode_segment`, `logical_segments`, and `validate` through
`logical_segments` accept only `%25`, `%2F`, and `%5C`. They reject lowercase
aliases (`%2f`, `%5c`) and every other percent token (`%41`, `%20`, `%2e`,
`%2`, a trailing `%`). Bare `%41` is not a literal `A` and it is not left in
place. The logical text `%41` is spelled `%2541`. A canonical string that
still contains `%41` is malformed.

For every valid canonical string `c`, `canonical_path(logical_segments(c))`
is exactly `c`. The check is exact equality. It does not call `.lower()`.

`Music/100%` is the two logical segments `Music` and `100%`, spelled
`Music/100%25`. A file whose name is the four characters `a/b` is one
segment, spelled `a%2Fb`. That is not the two folders `a` and `b`.
`a%5Cb` is the one logical segment `a\b`.

## HTTP ingress

`parse_qs` performs the one URL decode before path interpretation. Ingress
does not call `unquote` again. HTTP path parameters use an explicit
`path_schema` when they may contain legacy spellings:

- `path_schema=2` means the value is canonical. It accepts only `%25`, `%2F`,
  and `%5C` escapes, with lowercase hex normalized at HTTP ingress.
- `path_schema=1` means the once-decoded value is legacy text. It applies the
  legacy reference migration (literal percent signs, backslash separators,
  and removal of a configured remote prefix) exactly once.
- Without `path_schema`, ingress accepts only values whose v1 interpretation
  is unchanged and whose v2 spelling is valid. A percent-looking name,
  backslash alias, or remote-prefixed value that could mean different paths
  fails with HTTP 400 and asks the caller to choose schema 1 or 2.

Newly generated links and requests send `path_schema=2`. Page links that use
only unambiguous old paths redirect to the explicit v2 spelling. Repeated
`path` or `path_schema` parameters are rejected. This rule is applied after
the query parser's single decode; it never decodes the value a second time.

Ingress rewrites the lowercase hex of the three canonical escapes to
uppercase (`%2f` becomes `%2F`, `%5c` becomes `%5C`). It then validates the
result with the strict grammar. A client that puts canonical `a%2Fb` in a
query string percent-encodes it once more, so the raw query contains
`a%252Fb`. One query decode restores `a%2Fb`.

Every other percent token is rejected, including `%41`, `%2e`, and a bare
`%`. `clean_rel_path("%2e/%2e")` does not become `""`, and
`clean_rel_path("100%25")` stays `100%25`. `clean_rel_path(None)` and `""`
are the root.

## Exceptions

Defined in `dropbox_browser/paths.py`, on top of `BrowserError`:

| Type | Parents | Status | `code` |
| --- | --- | --- | --- |
| `CanonicalPathError` | `BrowserError`, `ValueError` | 400 | `invalid_path` |
| `AmbiguousPathError` | `CanonicalPathError` | 409 | `ambiguous_path` |
| `UnsupportedPathError` | `CanonicalPathError` | 400 | `unsupported_path` |
| `MissingPathError` | `CanonicalPathError` | 404 | `missing_path` |

`code` is also stored on `details`. HTTP handlers already catch
`BrowserError`, so these statuses reach the existing error response.
`resolve_local_source` returns `missing` and `unsupported` as status values.
`require_local_source` raises `MissingPathError` or `UnsupportedPathError`.
`resolve_matching_local_path` still returns a `Path` for a missing native
path so current callers can test `exists()`, and raises
`UnsupportedPathError` when the missing path cannot be created on Windows.

## Legacy migration

Nothing in the strict codec guesses whether `%` is an escape. Callers pass
a version or use the function that matches the stored shape.

- `from_legacy_rel_path` encodes an already decoded, slash-separated
  relative path. `Music/100%` becomes `Music/100%25`. It does not trim, does
  not fold `\`, and rejects a leading or trailing slash, an empty segment,
  `.`, `..`, and NUL/DEL/surrogates.
- `from_legacy_playlist_reference` is the only function that folds `\` to
  `/`. It strips leading and trailing `\r` and `\n` and does not strip
  spaces. It removes a `<remote>:` prefix only when `<remote>` is a
  case-sensitive member of `known_remotes` (default `("dropbox",)`). A
  single `/` immediately after that prefix is the remote separator. It does
  not strip `track: live.mp3` or `2026: mix/song.mp3`.
- `parse_versioned_path` dispatches on `schema_version`.
  `PATH_SCHEMA_LEGACY` is `1` and uses the playlist function, so `%41` is the
  three literal characters and becomes `%2541`. `PATH_SCHEMA_CANONICAL` is
  `2` and accepts only an already valid canonical string. Lowercase `%2f` is
  rejected there; HTTP ingress is the only place that rewrites it.

HTTP callers use the same version dispatch through `parse_http_path` and
`http_path_param`. The default for a missing `path_schema` is deliberately
limited to values that have the same interpretation in both versions; old
ambiguous URLs must be rebuilt with an explicit schema.

A literal slash that an older decoder already turned into a folder boundary
cannot be recovered. Migration does not invent one. Saved playlist files stay
path-only. This migration renames nothing on disk or in Dropbox.

## Sibling matching

`match_sibling_names` walks one directory's names in three passes.

1. **Exact string.** Every remote name with one exact local string is paired
   before any compatibility rule runs. The same exact string more than once
   on either side is `duplicate_remote` or `duplicate_local` and is not
   paired.
2. **Comparison key**, only for names still unmatched. One remote and one
   local in a key bucket become a compatibility match. Any other non-empty
   overlap of that bucket is `comparison_key` ambiguity. An exact name that
   already matched is not still in this pass, so `café` plus a decomposed
   sibling stays an exact match when the exact local name is present.
3. **Legacy Windows / rclone literal-escape scores**, only for names still
   unmatched. One unique best local name is a compatibility match. Two
   equally best locals, or two remotes that want the same local, are
   `legacy_windows` ambiguity. The scorer still recognizes `:` paired with
   `_`, a Windows-invalid character paired with a private-use character, and
   rclone's `U+201B` prefix on a literal fullwidth character. Those are
   candidate rules, not spelling rules. `U+201B` inside a canonical segment
   is an ordinary character.

`match_dropbox_names_to_local_names` returns the exact and compatibility
maps, or raises `AmbiguousPathError`. Dict inputs are matched on their keys,
which is the listing-row shape. `resolve_legacy_local_name` returns
`LocalNameResolution` with `exact`, `compatibility`, `missing`, or
`ambiguous`.

Duplicate exact remote sibling names remain duplicated through listing
resolution. The browse row is marked `Ambiguous`; stat, stream, thumbnail,
and sync requests for that path fail with HTTP 409 before reading or writing
bytes.

## Local names and resolution

`validate_local_native_segment` raises `UnsupportedPathError` when a decoded
segment cannot be a lossless Windows file name:

- empty, `.`, `..`
- a decoded `/` or `\`
- NUL, DEL, other C0 controls, and surrogates
- any `:` (`C:`, `C:foo`, `foo:ads`, `track: live`)
- `< > " | ? *`
- reserved device names, case-insensitively, bare or with any extension:
  `CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`
  (`CON.txt` and `NUL.tar.gz` are reserved)
- a trailing space or a trailing dot

`safe_join_local` parses with `logical_segments`, validates every decoded
segment, joins those segments, resolves symlinks, and rejects a result
outside `root.resolve()`.

`resolve_local_source` also parses with `logical_segments` and checks symlink
confinement at every step. In an existing directory it takes the stored
directory-entry name first. On Windows that check uses
`GetFinalPathNameByHandleW` so a case-insensitive open is not treated as an
exact spelling. Reserved names and names that contain `*` or `?` are never
passed to `CreateFile`; they are compared only with names `iterdir` returned.
A unique comparison-key or legacy Windows match is `compatibility` and the
returned `Path` is the object `iterdir` produced. No match that Windows can
create is `missing`. No match that Windows cannot create is `unsupported`.
Ambiguity raises.

## Rclone target

`remote_target(remote, canonical_rel_path)` decodes the canonical path and
joins the logical segments with `/`. `child_canonical_path` /
`child_remote_path` encode one logical listing name, such as `item["Name"]`,
and append it to an already canonical parent. `canonical_basename` returns
that decoded name for `Content-Disposition` and `mimetypes.guess_type`.
`parent_canonical_path("")` is `""`. `canonical_from_remote_path` strips only
the configured remote prefix, then encodes the remainder as a logical
slash-separated path.

The app does not apply rclone's character replacements before calling
rclone. That would double-encode. A decoded `%` is sent to rclone as `%`.
Canonical `%25` is not the rclone spelling of a percent sign.

### Pinned binary

Tool: `.tools/windows-x64/rclone.exe` v1.74.1 (go1.26.3, windows/amd64).
Session 1 did not open Dropbox or Drive. The probe was `rclone help backend`
plus a temp directory that was deleted afterward, and read-only `lsf` /
`lsjson` / `md5sum` against `:local:` and `:memory:`.

Help defaults read from that binary:

| Backend | Encoding default |
| --- | --- |
| Dropbox | `Slash,BackSlash,Del,RightSpace,InvalidUtf8,Dot` |
| Drive | `InvalidUtf8` |
| Local Windows | `Slash,LtGt,DoubleQuote,Colon,Question,Asterisk,Pipe,BackSlash,Ctl,RightSpace,RightPeriod,InvalidUtf8,Dot` |

Local help also says rclone does not normally rewrite names it reads back
from the filesystem.

Observed on 2026-12-01:

- `lsjson` of the temp directory returned `100%.txt`, `a%2Fb.txt`,
  `a%5Cb.txt`, and `percent%25.txt` unchanged. Percent text is literal.
- `md5sum` of `100%.txt` hashed that file. `100%25.txt` was a different path
  and was not found. `a%2Fb.txt` hashed the literal file name and was not
  the same object as `a/b.txt` (directory `a`, file `b.txt`).
- Both `/` and `\` addressed `sub/file.txt` and `a/b.txt`. Verbose
  `:local:...\\a\\b.txt` canonicalized to parent `.../a` and child `b.txt`.
  Verbose `:memory:foo\\bar` canonicalized to `:memory:foo/bar` before the
  backend ran, so the backslash fold is not limited to the local backend.
- `:memory:100%` stayed `:memory:100%`. `:memory:100%25` stayed a different
  path. `:memory:track: live` kept the colon after the remote separator.
- `:local:./track: live.txt` kept the colon in the canonical path, then
  Windows reported the path missing. Creating `colon:.txt` stored a file
  named `colon` (alternate data stream), not a file named `colon:.txt`.
- The OS rejected `*`, `?`, `"`, `|`, `<`, `>`, and a literal `/` or `\` in
  a file name. `trail.` and a trailing space both collapsed to `trail`.
  `CON` and `CON.txt` could be created and were listed back by rclone under
  those names. They stay unsupported for new native segments because a normal
  Win32 open of those names is a device, not a lossless file identity.

Consequence for `remote_target`: a decoded `/` or `\` raises
`UnsupportedPathError`. A decoded `%` is passed as `%`. A decoded `:` is
kept in the remote string, because this rclone preserves it and the Dropbox
encoding default does not include `Colon`. The local native boundary still
rejects `:`.

Dropbox Paper and other export-only Dropbox files, Drive native documents,
and Drive shortcuts are outside this byte path. They are unsupported. They
are not renamed or exported silently. A copy that cannot keep the canonical
spelling, including a Windows-impossible name, is blocked rather than
truncated or renamed.

`canonical_from_remote_path` accepts the configured remote whether it is a
bare prefix (`dropbox:`) or a subpath root (`dropbox:SubFolder` or
`dropbox:SubFolder/`). A different remote name is not a path. Folder workers,
batch sync, topbar CSS, and search sessions are unchanged by this contract.
