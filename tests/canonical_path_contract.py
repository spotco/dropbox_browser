"""Executable Phase 0 canonical-path contract.

This is a test helper, not production runtime. Phase 0a.1 is what moves the
codec behind ``clean_rel_path`` and the local resolver. The rules are specified
in ``docs/canonical-paths.md``.
"""
from __future__ import annotations

from dropbox_browser.windows_names import dropbox_local_name_equal, filename_compare_key

_ENCODED = {"%": "%25", "/": "%2F", "\\": "%5C"}
_DECODED = {"25": "%", "2F": "/", "5C": "\\"}


class CanonicalPathError(ValueError):
    """The text is not a canonical path or segment."""


class AmbiguousPathError(CanonicalPathError):
    """More than one candidate matches, or a file and folder collide."""


def encode_segment(logical: str) -> str:
    """Escape percent, slash, and backslash in one logical segment."""
    if logical in {"", ".", ".."}:
        raise CanonicalPathError("segment is empty or a traversal dot")
    if any(ord(char) in {0, 0x7F} for char in logical):
        raise CanonicalPathError("segment contains NUL or DEL")
    return "".join(_ENCODED.get(char, char) for char in logical)


def decode_segment(encoded: str) -> str:
    """Reverse only the three canonical escapes. Other percent text stays."""
    if encoded in {"", ".", ".."}:
        raise CanonicalPathError("segment is empty or a traversal dot")
    decoded: list[str] = []
    index = 0
    while index < len(encoded):
        char = encoded[index]
        if char == "%" and index + 2 < len(encoded):
            hex_code = encoded[index + 1:index + 3].upper()
            if hex_code in _DECODED and all(part in "0123456789ABCDEFabcdef" for part in encoded[index + 1:index + 3]):
                decoded.append(_DECODED[hex_code])
                index += 3
                continue
        decoded.append(char)
        index += 1
    logical = "".join(decoded)
    if logical in {"", ".", ".."} or any(ord(char) in {0, 0x7F} for char in logical):
        raise CanonicalPathError("decoded segment is empty, traversal, or control")
    if encode_segment(logical).lower() != encoded.lower():
        raise CanonicalPathError("escape did not round-trip")
    return logical


def canonical_path(logical_segments: list[str]) -> str:
    """Join logical segments into one canonical path. Root is an empty string."""
    if not logical_segments:
        return ""
    return "/".join(encode_segment(segment) for segment in logical_segments)


def logical_segments(canonical: str) -> list[str]:
    """Split a canonical path into logical segments."""
    if canonical == "":
        return []
    if "\\" in canonical:
        raise CanonicalPathError("backslash is not a path separator")
    if canonical.startswith("/") or canonical.endswith("/") or "//" in canonical:
        raise CanonicalPathError("empty path segment")
    encoded_parts = canonical.split("/")
    logical = [decode_segment(part) for part in encoded_parts]
    if logical and len(logical[0]) == 2 and logical[0][1] == ":" and logical[0][0].isascii() and logical[0][0].isalpha():
        raise CanonicalPathError("drive prefix")
    return logical


def from_http_query_value(value: str) -> str:
    """Accept the path after the query parser's single decode.

    The value must already be canonical. This function does not percent-decode.
    """
    logical_segments(value)
    return value


def from_legacy_cleaned_path(cleaned: str) -> str:
    """Map today's slash-folded relative path to canonical spelling."""
    if cleaned == "":
        return ""
    if "\\" in cleaned or cleaned.startswith("/") or cleaned.endswith("/"):
        raise CanonicalPathError("legacy path was not cleaned")
    return canonical_path(cleaned.split("/"))


def from_playlist_reference(value: str) -> str:
    """Map a stored playlist path to canonical spelling.

    A legacy ``remote:relative`` prefix is removed. Backslashes are the legacy
    playlist fold, not literal name characters. A logical slash inside a
    segment cannot be recovered from these stored strings.
    """
    text = value.strip().replace("\\", "/")
    if text.startswith("/"):
        text = text.lstrip("/")
    remote, separator, suffix = text.partition(":")
    if separator and "/" not in remote and remote != "":
        text = suffix.lstrip("/")
    return from_legacy_cleaned_path(text)


def comparison_key(canonical: str) -> tuple[str, ...]:
    """NFKC and casefold key. This finds candidates; it is not identity."""
    return tuple(filename_compare_key(segment) for segment in logical_segments(canonical))


def resolve_exact(candidates: list[str], wanted: str) -> str:
    """Return the one candidate with the same canonical spelling."""
    matches = [candidate for candidate in candidates if candidate == wanted]
    if len(matches) != 1:
        raise AmbiguousPathError(f"{len(matches)} exact matches")
    return matches[0]


def resolve_legacy_local_name(remote_logical: str, local_names: list[str]) -> str:
    """Pick one local name, or fail closed when the match is ambiguous."""
    exact = [name for name in local_names if name == remote_logical]
    if len(exact) > 1:
        raise AmbiguousPathError("duplicate exact local names")
    if len(exact) == 1:
        return exact[0]
    remote_key = filename_compare_key(remote_logical)
    by_key = [name for name in local_names if filename_compare_key(name) == remote_key]
    if len(by_key) > 1:
        raise AmbiguousPathError("normalization or case collision")
    if len(by_key) == 1:
        return by_key[0]
    legacy = [name for name in local_names if dropbox_local_name_equal(remote_logical, name)]
    if len(legacy) != 1:
        raise AmbiguousPathError("no unique legacy Windows match")
    return legacy[0]
