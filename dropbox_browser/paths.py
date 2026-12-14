"""Lossless canonical paths and the rclone/local resolution boundary.

A canonical path is a root-relative spelling. It is not a comparison key and
it is not a backend path. HTTP ingress may rewrite the lowercase forms of the
three canonical escapes to uppercase. Every other percent token is rejected.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from http import HTTPStatus
from pathlib import Path
import re
from typing import Any, Literal

from .errors import BrowserError

PATH_SCHEMA_LEGACY = 1
PATH_SCHEMA_CANONICAL = 2

_ESCAPE_TO_LOGICAL = {"25": "%", "2F": "/", "5C": "\\"}
_LOGICAL_TO_ESCAPE = {"%": "%25", "/": "%2F", "\\": "%5C"}
_CANONICAL_ESCAPE_HEX = frozenset(_ESCAPE_TO_LOGICAL)
BackendKind = Literal["local", "remote"]


class ResolutionStatus(StrEnum):
    EXACT = "exact"
    COMPATIBILITY = "compatibility"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED = "unsupported"


class CanonicalPathError(BrowserError, ValueError):
    """The text is not a canonical path, or it breaks a path boundary."""

    default_status = HTTPStatus.BAD_REQUEST
    default_code = "invalid_path"

    def __init__(
        self,
        message: str = "Invalid path.",
        *,
        status: HTTPStatus | None = None,
        details: dict[str, Any] | None = None,
        code: str | None = None,
    ) -> None:
        resolved_code = self.default_code if code is None else code
        payload = dict(details or {})
        payload.setdefault("code", resolved_code)
        super().__init__(status if status is not None else self.default_status, message, payload)
        self.code = resolved_code


class AmbiguousPathError(CanonicalPathError):
    """More than one sibling candidate matches one logical name."""

    default_status = HTTPStatus.CONFLICT
    default_code = "ambiguous_path"


class UnsupportedPathError(CanonicalPathError):
    """The canonical path cannot be addressed losslessly on this boundary."""

    default_status = HTTPStatus.BAD_REQUEST
    default_code = "unsupported_path"


class MissingPathError(CanonicalPathError):
    """A well-formed path has no object at the requested boundary."""

    default_status = HTTPStatus.NOT_FOUND
    default_code = "missing_path"


@dataclass(frozen=True)
class PhysicalSource:
    """One canonical path bound to an exact backend object reference."""

    canonical_path: str
    backend: BackendKind
    logical_segments: tuple[str, ...]
    physical_path: Path | str | None
    status: ResolutionStatus


_BAD_SCALARS_RE = re.compile(r"[\x00\x7f\ud800-\udfff]")


def _reject_bad_scalars(text: str) -> None:
    if _BAD_SCALARS_RE.search(text) is not None:
        raise CanonicalPathError("Path contains NUL, DEL, or a UTF-16 surrogate.")


def _is_drive_prefix(segment: str) -> bool:
    """True only for a two-character Windows drive prefix such as ``C:``.

    ``C:foo`` is not a drive prefix. It is a normal logical segment at the
    canonical layer and is rejected later by native Windows validation because
    any ``:`` is either drive-relative syntax or an alternate data stream.
    """
    return (
        len(segment) == 2
        and segment[1] == ":"
        and segment[0].isascii()
        and segment[0].isalpha()
    )


def encode_segment(logical: str) -> str:
    """Escape percent, slash, and backslash in one logical segment.

    Escapes are always the uppercase spellings ``%25``, ``%2F``, and ``%5C``.
    """
    if logical in {"", ".", ".."}:
        raise CanonicalPathError("Segment is empty or a traversal dot.")
    _reject_bad_scalars(logical)
    if "%" not in logical and "/" not in logical and "\\" not in logical:
        return logical
    return logical.replace("%", "%25").replace("/", "%2F").replace("\\", "%5C")


def decode_segment(encoded: str) -> str:
    """Reverse only uppercase ``%25``, ``%2F``, and ``%5C``.

    Lowercase aliases and every other percent token, including ``%41`` and a
    trailing ``%``, are malformed canonical text. They are not kept as literals.
    """
    if encoded in {"", ".", ".."}:
        raise CanonicalPathError("Segment is empty or a traversal dot.")
    _reject_bad_scalars(encoded)
    if "%" not in encoded:
        if "/" in encoded or "\\" in encoded:
            raise CanonicalPathError("Canonical escape did not round-trip.")
        return encoded
    decoded: list[str] = []
    index = 0
    while index < len(encoded):
        char = encoded[index]
        if char != "%":
            decoded.append(char)
            index += 1
            continue
        token = encoded[index + 1:index + 3]
        if len(token) != 2 or token not in _CANONICAL_ESCAPE_HEX:
            raise CanonicalPathError("Malformed canonical percent escape.")
        decoded.append(_ESCAPE_TO_LOGICAL[token])
        index += 3
    logical = "".join(decoded)
    if logical in {"", ".", ".."}:
        raise CanonicalPathError("Decoded segment is empty or a traversal dot.")
    _reject_bad_scalars(logical)
    if encode_segment(logical) != encoded:
        raise CanonicalPathError("Canonical escape did not round-trip.")
    return logical


def canonical_path(logical_segments_in: Iterable[str]) -> str:
    """Join logical segments into one canonical path. Root is an empty string."""
    segments = list(logical_segments_in)
    if not segments:
        return ""
    if _is_drive_prefix(segments[0]):
        raise CanonicalPathError("Drive prefix is not a canonical path.")
    return "/".join(encode_segment(segment) for segment in segments)


def logical_segments(canonical: str) -> list[str]:
    """Split one canonical path into decoded logical segments."""
    if canonical == "":
        return []
    if "\\" in canonical:
        raise CanonicalPathError("A raw backslash is not a canonical path separator.")
    if canonical.startswith("/") or canonical.endswith("/") or "//" in canonical:
        raise CanonicalPathError("Canonical path contains an empty segment.")
    logical = [decode_segment(part) for part in canonical.split("/")]
    if logical and _is_drive_prefix(logical[0]):
        raise CanonicalPathError("Drive prefix is not a canonical path.")
    return logical


def comparison_key(canonical: str) -> tuple[str, ...]:
    """NFKC and casefold for each decoded segment. This is not identity."""
    from .windows_names import filename_compare_key

    return tuple(filename_compare_key(segment) for segment in logical_segments(canonical))


def _canonicalize_http_escapes(value: str) -> str:
    """Rewrite lowercase canonical escapes and reject every other percent token."""
    if "\\" in value:
        raise CanonicalPathError("A raw backslash is not a canonical path separator.")
    rewritten: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "%":
            rewritten.append(char)
            index += 1
            continue
        token = value[index + 1:index + 3]
        if len(token) != 2 or any(part not in "0123456789ABCDEFabcdef" for part in token):
            raise CanonicalPathError("Malformed canonical percent escape.")
        hex_code = token.upper()
        if hex_code not in _CANONICAL_ESCAPE_HEX:
            raise CanonicalPathError("Malformed canonical percent escape.")
        rewritten.append("%" + hex_code)
        index += 3
    return "".join(rewritten)


def from_http_query_value(value: str) -> str:
    """Accept a path after the query parser's single URL decode.

    Lowercase ``%2f`` and ``%5c`` are rewritten to ``%2F`` and ``%5C``. The
    result is validated as canonical spelling. This function does not call
    ``unquote`` and does not turn backslashes into slashes.
    """
    if value == "":
        return ""
    canonical = _canonicalize_http_escapes(value)
    logical_segments(canonical)
    return canonical


def clean_rel_path(raw: str | None) -> str:
    """Return the canonical path for one already-decoded HTTP or API value."""
    if not raw:
        return ""
    return from_http_query_value(raw)


def from_legacy_rel_path(cleaned: str) -> str:
    """Encode one already-split legacy relative path.

    ``cleaned`` is slash-separated and already decoded. Percent signs are
    literal name characters. Whitespace is kept. A raw backslash is rejected
    here; only playlist migration folds backslashes.
    """
    if cleaned == "":
        return ""
    if "\\" in cleaned:
        raise CanonicalPathError("Legacy relative path contains a raw backslash.")
    if cleaned.startswith("/") or cleaned.endswith("/"):
        raise CanonicalPathError("Legacy relative path has a leading or trailing slash.")
    return canonical_path(cleaned.split("/"))


def _known_remote_names(known_remotes: Iterable[str]) -> set[str]:
    names: set[str] = set()
    for remote in known_remotes:
        name = remote.rstrip("/").rstrip(":")
        if name and ":" not in name and "/" not in name and "\\" not in name:
            names.add(name)
    return names


def _strip_known_remote_prefix(text: str, known_remotes: Iterable[str]) -> str:
    """Remove ``remote:`` only when ``remote`` is a configured remote name."""
    head, separator, tail = text.partition(":")
    if not separator or head not in _known_remote_names(known_remotes):
        return text
    if tail.startswith("/"):
        tail = tail[1:]
    return tail


def from_legacy_playlist_reference(value: str, *, known_remotes: Iterable[str] = ("dropbox",)) -> str:
    """Migrate one legacy playlist reference to canonical spelling.

    Trailing and leading ``\\r`` / ``\\n`` are line endings. Spaces inside
    names are kept. A ``remote:`` prefix is removed only when ``remote`` is a
    member of ``known_remotes``. Backslashes are folded only in this function.
    """
    text = value.strip("\r\n").replace("\\", "/")
    text = _strip_known_remote_prefix(text, known_remotes)
    return from_legacy_rel_path(text)


def parse_versioned_path(
    value: str,
    *,
    schema_version: int,
    known_remotes: Iterable[str] = ("dropbox",),
) -> str:
    """Dispatch on an explicit schema version.

    Version 1 is a legacy playlist/reference string: backslashes fold, a known
    remote prefix is removed, and ``%`` is a literal character. Version 2 is
    already canonical and is not rewritten except by validation. The version
    decides whether ``100%`` or ``%41`` is literal; the bytes are not guessed.
    """
    if isinstance(schema_version, bool) or schema_version not in {PATH_SCHEMA_LEGACY, PATH_SCHEMA_CANONICAL}:
        raise CanonicalPathError(f"Unsupported path schema version: {schema_version}.")
    if schema_version == PATH_SCHEMA_LEGACY:
        return from_legacy_playlist_reference(value, known_remotes=known_remotes)
    if value == "":
        return ""
    logical_segments(value)
    return value


def parse_http_path(value: str, schema: str | None, *, remote: str) -> str:
    """Interpret a path after query/form decoding, or from a JSON string."""
    if schema == str(PATH_SCHEMA_CANONICAL):
        return clean_rel_path(value)
    if schema not in (None, str(PATH_SCHEMA_LEGACY)):
        raise CanonicalPathError("Unsupported path_schema. Use path_schema=1 or path_schema=2.")

    remote_name = remote.partition(":")[0] if isinstance(remote, str) else "dropbox"
    legacy = parse_versioned_path(
        value, schema_version=PATH_SCHEMA_LEGACY, known_remotes=(remote_name,),
    )
    if schema is not None:
        return legacy
    # The legacy codec encodes literal percent signs and folds aliases.
    # Any change here needs an explicit interpretation, even if v2 is invalid.
    if legacy != value:
        raise CanonicalPathError(
            "Unversioned path needs migration. Use path_schema=1 for legacy text or path_schema=2 for canonical paths."
        )
    return clean_rel_path(value)


def http_path_schema(params: dict[str, list[str]]) -> str | None:
    schemas = params.get("path_schema", [])
    if len(schemas) > 1:
        raise CanonicalPathError("Specify path_schema once, using path_schema=1 or path_schema=2.")
    return schemas[0] if schemas else None


def http_path_param(params: dict[str, list[str]], *, remote: str, key: str = "path") -> str:
    values = params.get(key, [""])
    if len(values) > 1:
        raise CanonicalPathError(f"Specify {key!r} once.")
    return parse_http_path(values[0], http_path_schema(params), remote=remote)


_WINDOWS_RESERVED_BASENAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{index}" for index in range(1, 10)), *(f"lpt{index}" for index in range(1, 10))}
)
_WINDOWS_INVALID_NATIVE_CHARS = frozenset('<>:"|?*\\/')


def _is_reserved_windows_basename(segment: str) -> bool:
    base = segment.rstrip(" .").split(".", 1)[0]
    return base.casefold() in _WINDOWS_RESERVED_BASENAMES


def validate_local_native_segment(segment: str) -> None:
    """Reject a logical segment Windows cannot store losslessly.

    Any ``:`` is rejected. That covers a drive prefix (``C:``), a
    drive-relative segment (``C:foo``), and an alternate data stream
    (``foo:ads``). ``CON`` and ``CON.txt`` are reserved. A trailing space or
    dot is rejected because Windows strips it.
    """
    if segment in {"", ".", ".."}:
        raise UnsupportedPathError("Segment is empty or a traversal dot.")
    for char in segment:
        code = ord(char)
        if code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF:
            raise UnsupportedPathError("Segment contains a control character or a surrogate.")
    if any(char in _WINDOWS_INVALID_NATIVE_CHARS for char in segment):
        raise UnsupportedPathError("Segment contains a character Windows cannot store in a file name.")
    if segment.endswith(" ") or segment.endswith("."):
        raise UnsupportedPathError("Segment has a trailing space or dot.")
    if _is_reserved_windows_basename(segment):
        raise UnsupportedPathError("Segment is a reserved Windows device name.")


def is_local_native_segment(segment: str) -> bool:
    """Return whether ``segment`` can be created as a native local file name."""
    try:
        validate_local_native_segment(segment)
    except CanonicalPathError:
        return False
    return True


def _strip_win_extended_prefix(path: Path) -> Path:
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + text[8:])
    if text.startswith("\\\\?\\") and len(text) >= 6 and text[5] == ":":
        return Path(text[4:])
    return path


def _reject_resolved_escape(candidate: Path, root: Path) -> Path:
    resolved = _strip_win_extended_prefix(candidate.resolve())
    root_resolved = _strip_win_extended_prefix(root.resolve())
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise CanonicalPathError("Path escapes the configured local folder.")
    return resolved


def safe_join_local(root: Path, rel_path: str) -> Path:
    """Join a canonical path onto ``root`` using decoded native segments only."""
    segments = logical_segments(rel_path) if rel_path else []
    for segment in segments:
        validate_local_native_segment(segment)
    candidate = root
    for segment in segments:
        candidate = candidate / segment
    return _reject_resolved_escape(candidate, root)


def remote_target(remote: str, rel_path: str) -> str:
    """Build the rclone ``remote:path`` string for one canonical path.

    Segments are decoded first. Pinned rclone v1.74.1 on Windows turns both
    ``/`` and ``\\`` into separators before a backend sees the path, so a
    decoded slash or backslash cannot be addressed losslessly. A decoded
    percent is passed through as ``%``; rclone does not treat ``%25`` as an
    encoding of ``%``. A colon after the remote name is preserved.
    """
    prefix = remote.rstrip("/")
    if not rel_path:
        return prefix
    segments = logical_segments(rel_path)
    for segment in segments:
        if "/" in segment:
            raise UnsupportedPathError("A decoded slash cannot be addressed as one rclone path segment.")
        if "\\" in segment:
            raise UnsupportedPathError(
                "Pinned rclone v1.74.1 canonicalizes backslash to slash, so a decoded backslash cannot be addressed losslessly."
            )
    logical = "/".join(segments)
    if prefix.endswith(":"):
        return f"{prefix}{logical}"
    return f"{prefix}/{logical}" if prefix else logical


def resolve_remote_source(remote: str, canonical_rel_path: str) -> PhysicalSource:
    """Bind a canonical path to an rclone target, or report that it cannot be addressed."""
    segments = logical_segments(canonical_rel_path) if canonical_rel_path else []
    canonical = canonical_path(segments) if segments else ""
    try:
        target = remote_target(remote, canonical)
    except UnsupportedPathError:
        return PhysicalSource(
            canonical_path=canonical,
            backend="remote",
            logical_segments=tuple(segments),
            physical_path=None,
            status=ResolutionStatus.UNSUPPORTED,
        )
    return PhysicalSource(
        canonical_path=canonical,
        backend="remote",
        logical_segments=tuple(segments),
        physical_path=target,
        status=ResolutionStatus.EXACT,
    )


@lru_cache(maxsize=4096)
def _validate_canonical_parent(parent: str) -> None:
    logical_segments(parent)


def child_canonical_path(parent_canonical: str, logical_name: str) -> str:
    """Append one logical listing name to a canonical parent path."""
    parent = parent_canonical or ""
    if parent:
        _validate_canonical_parent(parent)
        encoded = encode_segment(logical_name)
        return f"{parent}/{encoded}"
    if _is_drive_prefix(logical_name):
        raise CanonicalPathError("Drive prefix is not a canonical path.")
    return encode_segment(logical_name)


def child_remote_path(rel_path: str, name: str) -> str:
    """Canonical child of ``rel_path`` for one logical ``item["Name"]``."""
    return child_canonical_path(rel_path, name)


def parent_canonical_path(canonical: str) -> str:
    """Return the parent canonical path. The parent of root is root."""
    segments = logical_segments(canonical) if canonical else []
    if not segments:
        return ""
    return canonical_path(segments[:-1])


def canonical_basename(canonical: str) -> str:
    """Decoded logical name of the last segment, or ``\"\"`` for root."""
    segments = logical_segments(canonical) if canonical else []
    if not segments:
        return ""
    return segments[-1]


def _configured_remote_prefix(remote: str) -> tuple[str, str] | None:
    """Split ``name:`` or ``name:sub/path`` into the remote name and logical subpath.

    A trailing slash is the rclone root separator. The name is the text before
    the first colon and cannot itself contain ``:``, ``/``, or ``\\``. A
    subpath may contain colons (``dropbox:track: live``). ``None`` means the
    string is not a configured remote prefix.
    """
    if not remote or "\\" in remote:
        return None
    trimmed = remote.rstrip("/")
    name, separator, subpath = trimmed.partition(":")
    if not separator or not name or any(char in name for char in ":/\\"):
        return None
    if subpath.startswith("/") or "//" in subpath or "\\" in subpath:
        return None
    return name, subpath


def canonical_from_remote_path(remote: str, remote_path: str) -> str | None:
    """Encode an rclone ``remote:logical/path`` when the remote prefix matches.

    Bare remotes (``dropbox:``) and subpath remotes (``dropbox:SubFolder`` or
    ``dropbox:SubFolder/``) both match, using the same boundary as
    ``remote_target``. The remainder is a logical slash-separated path.
    Percent characters in that remainder are literal. A different remote name,
    including ``gdrive:``, returns ``None``.
    """
    configured = _configured_remote_prefix(remote)
    if configured is None:
        return None
    name, subpath = configured
    prefix = f"{name}:"
    if remote_path.startswith(prefix):
        remainder = remote_path[len(prefix):]
        if remainder.startswith("/"):
            remainder = remainder[1:]
    elif not subpath and remote_path == name:
        remainder = ""
    else:
        return None
    if subpath:
        if remainder == subpath:
            remainder = ""
        elif remainder.startswith(subpath + "/"):
            remainder = remainder[len(subpath) + 1:]
        else:
            return None
    if remainder == "":
        return ""
    try:
        return from_legacy_rel_path(remainder)
    except CanonicalPathError:
        return None


def stat_is_reparse_or_symlink(st: Any, path: Path | None = None) -> bool:
    """Return True if an ``os.lstat`` result is a symlink, Windows junction, or name-surrogate reparse point.

    Non-surrogate reparse tags (Windows Cloud Files placeholders 0x9000xxxx,
    WOF 0x80000017) represent normal local entries and return False.
    """
    import os
    import stat as _stat

    if _stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_attr = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if attrs and (attrs & reparse_attr):
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        if reparse_tag == 0 or bool(reparse_tag & 0x20000000):
            return True
        return False
    if path is not None and not attrs and _stat.S_ISDIR(st.st_mode):
        is_junction = getattr(os.path, "isjunction", None)
        if callable(is_junction):
            try:
                if is_junction(path):
                    return True
            except OSError:
                pass
    return False


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if ``path`` is a symlink, Windows junction, or name-surrogate NTFS reparse point."""
    import os

    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat_is_reparse_or_symlink(st, path)


def resolve_local_source(local_root: Path, canonical_rel_path: str) -> PhysicalSource:
    """Resolve a canonical path against ``local_root``.

    The walk lives in ``windows_names`` because an existing directory entry
    wins over a path invented from the decoded spelling.
    """
    from .windows_names import resolve_local_source as resolve_local_source_impl

    return resolve_local_source_impl(local_root, canonical_rel_path)
