from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import unicodedata

from .paths import (
    AmbiguousPathError,
    CanonicalPathError,
    MissingPathError,
    PhysicalSource,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_path,
    is_local_native_segment,
    logical_segments,
)

WINDOWS_INVALID_FILENAME_CHARS = frozenset('<>:"\\|?*')
RCLONE_LITERAL_ESCAPE = "\u201b"
PRIVATE_USE_START = 0xE000
PRIVATE_USE_END = 0xF8FF


def filename_compare_key(name: str) -> str:
    """Return the exact Unicode-normalized comparison key for a name."""
    return unicodedata.normalize("NFKC", name).casefold()


def decode_rclone_literal_escapes(name: str) -> str:
    """Decode rclone's Windows literal marker in one filename segment.

    Rclone prefixes a literal fullwidth/compatibility character with ``‛`` when
    that character's normalized form is a Windows-invalid filename character.
    The marker distinguishes a literal Dropbox ``？`` from rclone's encoding of
    Dropbox ASCII ``?`` as local ``？``. Dropbox-facing names should not include
    the marker.
    """
    if RCLONE_LITERAL_ESCAPE not in name:
        return name
    decoded: list[str] = []
    index = 0
    while index < len(name):
        char = name[index]
        if char == RCLONE_LITERAL_ESCAPE and index + 1 < len(name):
            next_char = name[index + 1]
            if filename_compare_key(next_char) in WINDOWS_INVALID_FILENAME_CHARS:
                decoded.append(next_char)
                index += 2
                continue
        decoded.append(char)
        index += 1
    return "".join(decoded)


def decode_rclone_literal_escapes_path(rel_path: str) -> str:
    """Decode rclone literal markers in each segment of a canonical path.

    The path is parsed with ``logical_segments`` and rejoined with
    ``canonical_path``, so ``%25``, ``%2F``, and ``%5C`` stay canonical
    escapes instead of being split or decoded as separators.
    """
    if not rel_path:
        return ""
    segments = logical_segments(rel_path)
    if not segments:
        return ""
    return canonical_path(decode_rclone_literal_escapes(segment) for segment in segments)


def _is_private_use(char: str) -> bool:
    codepoint = ord(char)
    return PRIVATE_USE_START <= codepoint <= PRIVATE_USE_END


def _windows_safe_match_score(dropbox_name: str, local_name: str) -> tuple[int, int, int] | None:
    remote = filename_compare_key(dropbox_name)
    local = filename_compare_key(local_name)
    if len(remote) != len(local):
        return None
    underscore_colon_replacements = 0
    private_use_replacements = 0
    total_replacements = 0
    for remote_char, local_char in zip(remote, local):
        if remote_char == local_char:
            continue
        if remote_char == ":" and local_char == "_":
            underscore_colon_replacements += 1
            total_replacements += 1
            continue
        if remote_char in WINDOWS_INVALID_FILENAME_CHARS and _is_private_use(local_char):
            private_use_replacements += 1
            total_replacements += 1
            continue
        return None
    return (underscore_colon_replacements, private_use_replacements, total_replacements)


def _rclone_literal_escape_match_score(dropbox_name: str, local_name: str) -> tuple[int, int, int] | None:
    """Match rclone's Windows escape marker for literal compatibility chars.

    With rclone's default Windows local encoding, remote ASCII ``?`` becomes
    local fullwidth ``？`` while remote literal fullwidth ``？`` becomes local
    ``‛？``. The marker is only accepted when it prefixes the exact Dropbox
    character, which avoids merging a Dropbox ASCII ``?`` with an escaped
    fullwidth local name.
    """
    remote_index = 0
    local_index = 0
    escaped_literals = 0
    while remote_index < len(dropbox_name) and local_index < len(local_name):
        local_char = local_name[local_index]
        if local_char == RCLONE_LITERAL_ESCAPE and local_index + 1 < len(local_name):
            escaped_char = local_name[local_index + 1]
            remote_char = dropbox_name[remote_index]
            if (
                remote_char == escaped_char
                and filename_compare_key(escaped_char) in WINDOWS_INVALID_FILENAME_CHARS
            ):
                escaped_literals += 1
                remote_index += 1
                local_index += 2
                continue
            return None
        if filename_compare_key(dropbox_name[remote_index]) != filename_compare_key(local_char):
            return None
        remote_index += 1
        local_index += 1
    if remote_index != len(dropbox_name) or local_index != len(local_name) or escaped_literals == 0:
        return None
    return (0, 0, escaped_literals)


def dropbox_local_name_equal(dropbox_name: str, local_name: str) -> bool:
    """Return True when a Dropbox name matches a Windows-safe local variant."""
    if filename_compare_key(dropbox_name) == filename_compare_key(local_name):
        return True
    return (
        _windows_safe_match_score(dropbox_name, local_name) is not None
        or _rclone_literal_escape_match_score(dropbox_name, local_name) is not None
    )


@dataclass(frozen=True)
class SiblingAmbiguity:
    """One fail-closed collision inside a sibling set."""

    kind: str
    remote_names: tuple[str, ...]
    local_names: tuple[str, ...]


@dataclass(frozen=True)
class SiblingMatchResult:
    """Exact matches are decided before any compatibility rule runs."""

    exact_matches: dict[str, str]
    compatibility_matches: dict[str, str]
    unmatched_remote: tuple[str, ...]
    unmatched_local: tuple[str, ...]
    ambiguous: tuple[SiblingAmbiguity, ...]

    def matched_names(self) -> dict[str, str]:
        return {**self.exact_matches, **self.compatibility_matches}


@dataclass(frozen=True)
class LocalNameResolution:
    """One logical name resolved against one sibling set."""

    status: ResolutionStatus
    local_name: str | None = None
    candidates: tuple[str, ...] = ()


def _legacy_match_score(remote_name: str, local_name: str) -> tuple[int, int, int] | None:
    return _windows_safe_match_score(remote_name, local_name) or _rclone_literal_escape_match_score(remote_name, local_name)


def match_sibling_names(remote_names: Iterable[str], local_names: Iterable[str]) -> SiblingMatchResult:
    """Match one sibling set without picking a winner for a collision.

    Pass 1 pairs exact strings. Pass 2 pairs one remaining comparison key with
    one remaining local name. Pass 3 pairs one remaining legacy Windows
    candidate. A duplicate exact name, a comparison-key pileup, or two equally
    good legacy candidates is recorded on ``ambiguous`` and is not matched.
    """
    remote_list = list(remote_names)
    local_list = list(local_names)
    ambiguities: list[SiblingAmbiguity] = []
    remote_counts = Counter(remote_list)
    local_counts = Counter(local_list)
    duplicate_remote = tuple(name for name, count in remote_counts.items() if count > 1)
    duplicate_local = tuple(name for name, count in local_counts.items() if count > 1)
    if duplicate_remote:
        ambiguities.append(SiblingAmbiguity("duplicate_remote", duplicate_remote, ()))
    if duplicate_local:
        ambiguities.append(SiblingAmbiguity("duplicate_local", (), duplicate_local))
    blocked = set(duplicate_remote) | set(duplicate_local)

    exact_matches: dict[str, str] = {}
    used_local: set[str] = set()
    for remote_name in remote_list:
        if remote_name in blocked or remote_name in exact_matches:
            continue
        if remote_counts[remote_name] == 1 and local_counts[remote_name] == 1:
            exact_matches[remote_name] = remote_name
            used_local.add(remote_name)

    remaining_remote = [name for name in remote_list if name not in exact_matches and name not in blocked]
    remaining_local = [name for name in local_list if name not in used_local and name not in blocked]
    remote_by_key: dict[str, list[str]] = {}
    local_by_key: dict[str, list[str]] = {}
    for name in remaining_remote:
        remote_by_key.setdefault(filename_compare_key(name), []).append(name)
    for name in remaining_local:
        local_by_key.setdefault(filename_compare_key(name), []).append(name)

    compatibility_matches: dict[str, str] = {}
    consumed_remote: set[str] = set()
    consumed_local: set[str] = set()
    for key, remotes in remote_by_key.items():
        locals_for_key = local_by_key.get(key, [])
        if not remotes or not locals_for_key:
            continue
        if len(remotes) == 1 and len(locals_for_key) == 1:
            compatibility_matches[remotes[0]] = locals_for_key[0]
            consumed_remote.add(remotes[0])
            consumed_local.add(locals_for_key[0])
            continue
        ambiguities.append(SiblingAmbiguity("comparison_key", tuple(remotes), tuple(locals_for_key)))
        consumed_remote.update(remotes)
        consumed_local.update(locals_for_key)

    pass3_remote = [name for name in remaining_remote if name not in consumed_remote]
    pass3_local = [name for name in remaining_local if name not in consumed_local]
    best_locals: dict[str, list[str]] = {}
    for remote_name in pass3_remote:
        scored: list[tuple[tuple[int, int, int], str]] = []
        for local_name in pass3_local:
            score = _legacy_match_score(remote_name, local_name)
            if score is not None:
                scored.append((score, local_name))
        if not scored:
            continue
        best_score = min(score for score, _local_name in scored)
        best_locals[remote_name] = [local_name for score, local_name in scored if score == best_score]

    blocked_legacy_locals: set[str] = set()
    for remote_name, locals_for_remote in best_locals.items():
        if len(locals_for_remote) != 1:
            ambiguities.append(SiblingAmbiguity("legacy_windows", (remote_name,), tuple(locals_for_remote)))
            blocked_legacy_locals.update(locals_for_remote)
    claimed: dict[str, list[str]] = {}
    for remote_name, locals_for_remote in best_locals.items():
        if len(locals_for_remote) != 1:
            continue
        local_name = locals_for_remote[0]
        if local_name in blocked_legacy_locals:
            ambiguities.append(SiblingAmbiguity("legacy_windows", (remote_name,), (local_name,)))
            continue
        claimed.setdefault(local_name, []).append(remote_name)
    for local_name, remotes in claimed.items():
        if len(remotes) == 1:
            compatibility_matches[remotes[0]] = local_name
            continue
        ambiguities.append(SiblingAmbiguity("legacy_windows", tuple(remotes), (local_name,)))

    matched_remote = set(exact_matches) | set(compatibility_matches)
    matched_local = set(exact_matches.values()) | set(compatibility_matches.values())
    ambiguous_remote = {name for item in ambiguities for name in item.remote_names}
    ambiguous_local = {name for item in ambiguities for name in item.local_names}
    unmatched_remote = tuple(
        name for name in dict.fromkeys(remote_list) if name not in matched_remote and name not in ambiguous_remote
    )
    unmatched_local = tuple(
        name for name in dict.fromkeys(local_list) if name not in matched_local and name not in ambiguous_local
    )
    return SiblingMatchResult(
        exact_matches=exact_matches,
        compatibility_matches=compatibility_matches,
        unmatched_remote=unmatched_remote,
        unmatched_local=unmatched_local,
        ambiguous=tuple(ambiguities),
    )


def match_dropbox_names_to_local_names(dropbox_names: Iterable[str], local_names: Iterable[str]) -> dict[str, str]:
    """Return exact and unambiguous compatibility matches for one folder.

    Any ambiguous collision raises ``AmbiguousPathError``. Dict inputs match
    on their keys, which is the listing row shape.
    """
    result = match_sibling_names(dropbox_names, local_names)
    if result.ambiguous:
        first = result.ambiguous[0]
        raise AmbiguousPathError(
            "Sibling name match is ambiguous.",
            details={
                "kind": first.kind,
                "remote_names": list(first.remote_names),
                "local_names": list(first.local_names),
            },
        )
    return result.matched_names()


def resolve_legacy_local_name(remote_logical: str, local_names: Iterable[str]) -> LocalNameResolution:
    """Resolve one logical name. Missing is not an error. Ambiguous does not raise."""
    result = match_sibling_names([remote_logical], local_names)
    if result.ambiguous:
        candidates: list[str] = []
        for item in result.ambiguous:
            candidates.extend(item.local_names)
        return LocalNameResolution(
            status=ResolutionStatus.AMBIGUOUS,
            candidates=tuple(dict.fromkeys(candidates)),
        )
    if remote_logical in result.exact_matches:
        return LocalNameResolution(status=ResolutionStatus.EXACT, local_name=result.exact_matches[remote_logical])
    if remote_logical in result.compatibility_matches:
        return LocalNameResolution(
            status=ResolutionStatus.COMPATIBILITY,
            local_name=result.compatibility_matches[remote_logical],
        )
    return LocalNameResolution(status=ResolutionStatus.MISSING)


def find_matching_local_name(dropbox_name: str, local_names: Iterable[str]) -> str | None:
    """Return the one matching local name, or None when the name is absent.

    An ambiguous sibling set raises ``AmbiguousPathError``.
    """
    return match_dropbox_names_to_local_names([dropbox_name], local_names).get(dropbox_name)


def _reject_escape(path: Path, root_resolved: Path) -> None:
    resolved = path.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise CanonicalPathError("Path escapes the configured local folder.")


def _win32_stored_leaf_name(path: Path) -> str | None:
    """Return the directory entry's stored leaf, without listing siblings.

    ``CreateFileW`` is case-insensitive, so the stored name from
    ``GetFinalPathNameByHandleW`` is what decides an exact match. Names that
    contain ``*`` or ``?`` never reach this helper.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    get_final = kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    text = os.path.abspath(path)
    if text.startswith("\\\\?\\"):
        native = text
    elif text.startswith("\\\\"):
        native = "\\\\?\\UNC\\" + text[2:]
    else:
        native = "\\\\?\\" + text
    file_read_attributes = 0x80
    file_share_all = 0x7
    open_existing = 3
    flags = 0x02000000 | 0x00200000
    handle = create_file(native, file_read_attributes, file_share_all, None, open_existing, flags, None)
    invalid = int(wintypes.HANDLE(-1).value)
    if handle is None or int(handle) in {0, invalid}:
        return None
    try:
        size = 32768
        buffer = ctypes.create_unicode_buffer(size)
        written = int(get_final(handle, buffer, size, 0))
        if written <= 0 or written >= size:
            return None
        stored = buffer.value
    finally:
        close_handle(handle)
    if stored.startswith("\\\\?\\UNC\\"):
        stored = "\\\\" + stored[8:]
    elif stored.startswith("\\\\?\\"):
        stored = stored[4:]
    return Path(stored).name


def _exact_stored_child(parent: Path, name: str) -> Path | None:
    if os.name != "nt":
        candidate = parent / name
        if candidate.name == name and (candidate.exists() or candidate.is_symlink()):
            return candidate
        return None
    if _win32_stored_leaf_name(parent / name) != name:
        return None
    return parent / name


def _unresolved_local_source(
    canonical: str,
    segments: list[str],
    current: Path,
    remaining: list[str],
) -> PhysicalSource:
    if any(not is_local_native_segment(segment) for segment in remaining):
        return PhysicalSource(
            canonical_path=canonical,
            backend="local",
            logical_segments=tuple(segments),
            physical_path=None,
            status=ResolutionStatus.UNSUPPORTED,
        )
    missing = current
    for segment in remaining:
        missing = missing / segment
    return PhysicalSource(
        canonical_path=canonical,
        backend="local",
        logical_segments=tuple(segments),
        physical_path=missing,
        status=ResolutionStatus.MISSING,
    )


def _match_with_reservation(
    current: Path,
    segment: str,
    parent_rel: str,
    sibling_names_for_parent: Callable[[str], Sequence[str] | None],
    root_resolved: Path,
    *,
    legacy_when_unlisted: bool = False,
) -> tuple[Path, ResolutionStatus] | None:
    """Match one segment after exact names have reserved their local entries.

    An exact stored child of this segment is that object. Compatibility runs
    only against names the authoritative sibling list did not already reserve.
    ``None`` from the provider means the sibling list is unavailable, so a
    compatibility match is refused instead of serving another object's bytes.
    """
    if is_local_native_segment(segment):
        exact = _exact_stored_child(current, segment)
        if exact is not None:
            _reject_escape(exact, root_resolved)
            return exact, ResolutionStatus.EXACT
    remote_names = sibling_names_for_parent(parent_rel)
    if remote_names is None:
        if legacy_when_unlisted:
            return _match_existing_child(current, segment, root_resolved)
        return None
    names = list(remote_names)
    if segment not in names:
        names.append(segment)
    try:
        children = list(current.iterdir())
    except OSError:
        return None
    result = match_sibling_names(names, [child.name for child in children])
    for item in result.ambiguous:
        if segment in item.remote_names:
            raise AmbiguousPathError(
                f"Local match for {segment!r} is ambiguous.",
                details={"candidates": list(item.local_names)},
            )
    local_name = result.matched_names().get(segment)
    if local_name is None:
        return None
    match = next(child for child in children if child.name == local_name)
    _reject_escape(match, root_resolved)
    status = ResolutionStatus.EXACT if local_name == segment else ResolutionStatus.COMPATIBILITY
    return match, status


def _match_existing_child(
    current: Path,
    segment: str,
    root_resolved: Path,
) -> tuple[Path, ResolutionStatus] | None:
    # Reserved names and wildcard characters are not opened with CreateFile.
    # They are matched only against names iterdir already returned.
    if is_local_native_segment(segment):
        exact = _exact_stored_child(current, segment)
        if exact is not None:
            _reject_escape(exact, root_resolved)
            return exact, ResolutionStatus.EXACT
    try:
        children = list(current.iterdir())
    except OSError:
        return None
    resolution = resolve_legacy_local_name(segment, [child.name for child in children])
    if resolution.status == ResolutionStatus.AMBIGUOUS:
        raise AmbiguousPathError(
            f"Local match for {segment!r} is ambiguous.",
            details={"candidates": list(resolution.candidates)},
        )
    if resolution.local_name is None:
        return None
    match = next(child for child in children if child.name == resolution.local_name)
    _reject_escape(match, root_resolved)
    return match, resolution.status


def resolve_local_source(
    local_root: Path,
    canonical_rel_path: str,
    sibling_names_for_parent: Callable[[str], Sequence[str] | None] | None = None,
    *,
    legacy_when_unlisted: bool = False,
) -> PhysicalSource:
    """Walk ``canonical_rel_path`` one segment at a time under ``local_root``.

    An exact directory entry is taken before any compatibility rule. When
    ``sibling_names_for_parent`` is provided, each compatibility step uses that
    parent's authoritative sibling names so an exact sibling keeps its local
    entry. ``None`` from the provider refuses a compatibility match unless
    ``legacy_when_unlisted`` is set, which keeps the independent local walk
    when that parent has no stored listing. A symlink is rejected when its
    target leaves ``local_root``. A
    missing native path is ``missing``. A missing path Windows cannot create
    is ``unsupported``. Ambiguous siblings raise ``AmbiguousPathError``.
    """
    segments = logical_segments(canonical_rel_path) if canonical_rel_path else []
    canonical = canonical_path(segments) if segments else ""
    root_resolved = local_root.resolve()
    current = local_root
    status = ResolutionStatus.EXACT
    parent_rel = ""
    _reject_escape(current, root_resolved)
    for index, segment in enumerate(segments):
        _reject_escape(current, root_resolved)
        if not current.exists() or not current.is_dir():
            return _unresolved_local_source(canonical, segments, current, segments[index:])
        if sibling_names_for_parent is None:
            matched = _match_existing_child(current, segment, root_resolved)
        else:
            matched = _match_with_reservation(
                current,
                segment,
                parent_rel,
                sibling_names_for_parent,
                root_resolved,
                legacy_when_unlisted=legacy_when_unlisted,
            )
        if matched is None:
            return _unresolved_local_source(canonical, segments, current, segments[index:])
        child, child_status = matched
        if child_status != ResolutionStatus.EXACT:
            status = ResolutionStatus.COMPATIBILITY
        current = child
        parent_rel = canonical_path([*logical_segments(parent_rel), segment])
    return PhysicalSource(
        canonical_path=canonical,
        backend="local",
        logical_segments=tuple(segments),
        physical_path=current,
        status=status,
    )


def resolve_matching_local_path(local_root: Path, rel_path: str) -> Path:
    """Return the filesystem path for an exact, compatibility, or missing native path.

    ``unsupported`` raises. ``ambiguous`` raises from the walk. A missing
    native path is returned so existing callers can test ``exists()``.
    """
    source = resolve_local_source(local_root, rel_path)
    if source.status == ResolutionStatus.UNSUPPORTED or not isinstance(source.physical_path, Path):
        raise UnsupportedPathError("Path cannot be represented as a local file name.")
    return source.physical_path


def require_local_source(local_root: Path, canonical_rel_path: str) -> PhysicalSource:
    """Return an existing local source, or raise when it is missing or unsupported."""
    source = resolve_local_source(local_root, canonical_rel_path)
    if source.status == ResolutionStatus.MISSING:
        raise MissingPathError("Local path does not exist.")
    if source.status == ResolutionStatus.UNSUPPORTED:
        raise UnsupportedPathError("Path cannot be represented as a local file name.")
    return source
