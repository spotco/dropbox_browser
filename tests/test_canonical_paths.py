"""Canonical-path fixtures against the production codec."""
from __future__ import annotations

import json
import tempfile
import unittest
import unicodedata
from pathlib import Path
from unittest.mock import patch

from dropbox_browser.paths import (
    PATH_SCHEMA_CANONICAL,
    PATH_SCHEMA_LEGACY,
    AmbiguousPathError,
    CanonicalPathError,
    MissingPathError,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_basename,
    canonical_from_remote_path,
    canonical_path,
    child_canonical_path,
    clean_rel_path,
    comparison_key,
    decode_segment,
    encode_segment,
    from_http_query_value,
    from_legacy_playlist_reference,
    from_legacy_rel_path,
    logical_segments,
    parent_canonical_path,
    parse_versioned_path,
    remote_target,
    resolve_remote_source,
    safe_join_local,
    validate_local_native_segment,
)
from dropbox_browser.photo_map_cache import PhotoMapCache, _cache_file_path, photo_map_cache_key
from dropbox_browser.windows_names import (
    decode_rclone_literal_escapes_path,
    match_dropbox_names_to_local_names,
    match_sibling_names,
    require_local_source,
    resolve_legacy_local_name,
    resolve_local_source,
    resolve_matching_local_path,
)

# Names kept so the original round-trip cases call the production codec directly.
production_canonical_path = canonical_path
production_comparison_key = comparison_key
production_decode_segment = decode_segment
production_encode_segment = encode_segment
production_from_http_query_value = from_http_query_value
production_logical_segments = logical_segments
production_resolve_legacy_local_name = resolve_legacy_local_name
ProductionAmbiguousPathError = AmbiguousPathError
ProductionCanonicalPathError = CanonicalPathError
from_legacy_cleaned_path = from_legacy_rel_path
from_playlist_reference = from_legacy_playlist_reference


FIXTURES = [
    ["cafe", "caf\u00e9"],
    ["cafe-nfd", "cafe\u0301"],
    ["cjk", "\u97f3\u697d"],
    ["emoji", "\U0001f3b5"],
    ["fullwidth-digit", "\uff11"],
    ["fi-ligature", "\ufb01"],
    ["private-use", "a\ue000b"],
    ["rclone-marker", "note\u201b"],
    ["percent", "100%"],
    ["literal-slash", "a/b"],
    ["literal-backslash", "a\\b"],
    ["encoded-looking", "%41"],
    ["trailing-space", "notes "],
    ["trailing-dot", "notes."],
    ["reserved", "CON"],
    ["colon", "track: live"],
    ["mixed", "\uff11/\u97f3\u697d/100%"],
]


class CanonicalRoundTripTests(unittest.TestCase):
    def test_fixture_matrix_round_trips_and_keeps_distinct_spellings(self) -> None:
        spelled = {}
        for name, logical in FIXTURES:
            with self.subTest(name=name):
                if name == "mixed":
                    segments = ["\uff11", "\u97f3\u697d", "100%"]
                elif name == "literal-slash":
                    segments = ["a/b"]
                else:
                    segments = [logical]
                spelled[name] = canonical_path(segments)
                self.assertEqual(logical_segments(spelled[name]), segments)
                self.assertEqual(canonical_path(logical_segments(spelled[name])), spelled[name])
        self.assertNotEqual(spelled["cafe"], spelled["cafe-nfd"])
        self.assertNotEqual(spelled["fullwidth-digit"], canonical_path(["1"]))
        self.assertNotEqual(spelled["fi-ligature"], canonical_path(["fi"]))
        self.assertEqual(comparison_key(spelled["cafe"]), comparison_key(spelled["cafe-nfd"]))
        self.assertEqual(comparison_key(spelled["fullwidth-digit"]), comparison_key(canonical_path(["1"])))
        self.assertNotEqual(comparison_key(spelled["trailing-space"]), comparison_key(canonical_path(["notes"])))
        self.assertNotEqual(comparison_key(spelled["trailing-dot"]), comparison_key(canonical_path(["notes"])))
        self.assertEqual(comparison_key(spelled["reserved"]), comparison_key(canonical_path(["con"])))
        self.assertNotEqual(spelled["reserved"], canonical_path(["con"]))

    def test_http_boundary_does_not_decode_a_second_time(self) -> None:
        canonical = canonical_path(["a/b", "100%"])
        self.assertEqual(from_http_query_value(canonical), canonical)
        self.assertEqual(logical_segments(canonical), ["a/b", "100%"])
        self.assertEqual(encode_segment("%41"), "%2541")
        self.assertEqual(decode_segment("%2541"), "%41")

    def test_structural_hazards_fail_closed(self) -> None:
        for value in ("..", "a/../b", "a//b", "/a", "a/", "C:/Windows", "\\\\server\\share", "a\\b", "a/\x00"):
            with self.subTest(value=value):
                with self.assertRaises(CanonicalPathError):
                    logical_segments(value)
        for segment in ("", ".", "..", "\x00", "\x7f"):
            with self.subTest(segment=segment):
                with self.assertRaises(CanonicalPathError):
                    encode_segment(segment)

    def test_legacy_url_and_playlist_migration_preserves_visible_spelling(self) -> None:
        self.assertEqual(from_legacy_cleaned_path("Music/100%"), canonical_path(["Music", "100%"]))
        self.assertEqual(from_legacy_cleaned_path(""), "")
        self.assertEqual(
            from_playlist_reference("dropbox:Music/song.mp3"),
            canonical_path(["Music", "song.mp3"]),
        )
        self.assertEqual(
            from_playlist_reference("Music\\song.mp3"),
            canonical_path(["Music", "song.mp3"]),
        )
        self.assertEqual(from_playlist_reference("CON"), "CON")

    def test_exact_identity_and_ambiguous_local_matches_fail_closed(self) -> None:
        composed = canonical_path(["caf\u00e9"])
        decomposed = canonical_path(["cafe\u0301"])
        exact = match_sibling_names([composed, decomposed], [composed])
        self.assertEqual(exact.exact_matches[composed], composed)
        self.assertEqual(exact.ambiguous, ())
        with self.assertRaises(AmbiguousPathError):
            match_dropbox_names_to_local_names([composed, composed], [composed])
        compatible = resolve_legacy_local_name("caf\u00e9", ["cafe\u0301"])
        self.assertEqual(compatible.status, ResolutionStatus.COMPATIBILITY)
        self.assertEqual(compatible.local_name, "cafe\u0301")
        preferred = resolve_legacy_local_name("caf\u00e9", ["caf\u00e9", "cafe\u0301"])
        self.assertEqual(preferred.status, ResolutionStatus.EXACT)
        self.assertEqual(preferred.local_name, "caf\u00e9")
        self.assertEqual(
            resolve_legacy_local_name("caf\u00e9", ["Caf\u00e9", "cafe\u0301"]).status,
            ResolutionStatus.AMBIGUOUS,
        )
        with self.assertRaises(AmbiguousPathError):
            match_dropbox_names_to_local_names(["caf\u00e9"], ["Caf\u00e9", "cafe\u0301"])
        with self.assertRaises(AmbiguousPathError):
            match_dropbox_names_to_local_names(["Readme"], ["readme", "README"])
        self.assertEqual(resolve_legacy_local_name("a?b", ["a\uff1fb"]).local_name, "a\uff1fb")
        self.assertNotEqual(unicodedata.normalize("NFC", "cafe\u0301"), "cafe\u0301")


class ProductionCanonicalContractTests(unittest.TestCase):
    def test_fixture_matrix_round_trips_with_uppercase_escapes_only(self) -> None:
        spelled = {}
        for name, logical in FIXTURES:
            with self.subTest(name=name):
                if name == "mixed":
                    segments = ["\uff11", "\u97f3\u697d", "100%"]
                elif name == "literal-slash":
                    segments = ["a/b"]
                else:
                    segments = [logical]
                spelled[name] = production_canonical_path(segments)
                self.assertEqual(production_logical_segments(spelled[name]), segments)
                self.assertEqual(production_canonical_path(production_logical_segments(spelled[name])), spelled[name])
        self.assertEqual(spelled["percent"], "100%25")
        self.assertEqual(spelled["literal-slash"], "a%2Fb")
        self.assertEqual(spelled["literal-backslash"], "a%5Cb")
        self.assertEqual(spelled["encoded-looking"], "%2541")
        self.assertNotEqual(spelled["cafe"], spelled["cafe-nfd"])
        self.assertEqual(production_comparison_key(spelled["cafe"]), production_comparison_key(spelled["cafe-nfd"]))
        self.assertNotEqual(spelled["literal-slash"].lower(), spelled["literal-slash"])

    def test_strict_decode_rejects_lowercase_aliases_and_malformed_percents(self) -> None:
        self.assertEqual(production_encode_segment("%41"), "%2541")
        self.assertEqual(production_decode_segment("%2541"), "%41")
        for value in ("%2f", "%5c", "%41", "%20", "%2e", "%2", "%", "100%", "a%2fb", "a%"):
            with self.subTest(value=value):
                with self.assertRaises(ProductionCanonicalPathError):
                    production_decode_segment(value)
        for value in ("..", "a/../b", "a//b", "/a", "a/", "C:", "C:/Windows", "\\\\server\\share", "a\\b", "a/\x00"):
            with self.subTest(value=value):
                with self.assertRaises(ProductionCanonicalPathError):
                    production_logical_segments(value)
        self.assertEqual(production_logical_segments("C:foo"), ["C:foo"])
        self.assertEqual(production_logical_segments("track: live"), ["track: live"])
        self.assertEqual(production_logical_segments("a%2Fb"), ["a/b"])
        self.assertEqual(production_logical_segments("a%5Cb"), ["a\\b"])

    def test_http_ingress_canonicalizes_escape_case_and_rejects_the_rest(self) -> None:
        canonical = production_canonical_path(["a/b", "100%"])
        self.assertEqual(production_from_http_query_value(canonical), canonical)
        self.assertEqual(clean_rel_path("a%2Fb"), "a%2Fb")
        self.assertEqual(clean_rel_path("100%25"), "100%25")
        self.assertEqual(clean_rel_path("a%2fb/b%5cc"), "a%2Fb/b%5Cc")
        self.assertEqual(clean_rel_path(None), "")
        self.assertEqual(clean_rel_path(""), "")
        for value in ("a\\b", "%41", "100%", "%2e/%2e", "a/./b", "a//b", "/a", ".." ):
            with self.subTest(value=value):
                with self.assertRaises(ProductionCanonicalPathError):
                    clean_rel_path(value)

    def test_legacy_migration_is_explicit_and_does_not_guess_or_trim(self) -> None:
        self.assertEqual(from_legacy_rel_path("Music/100%"), "Music/100%25")
        self.assertEqual(from_legacy_rel_path("Music/song.mp3 "), production_canonical_path(["Music", "song.mp3 "]))
        self.assertEqual(from_legacy_rel_path(""), "")
        with self.assertRaises(ProductionCanonicalPathError):
            from_legacy_rel_path("Music\\100%")
        self.assertEqual(
            from_legacy_playlist_reference("dropbox:Music\\song.mp3\r\n"),
            production_canonical_path(["Music", "song.mp3"]),
        )
        self.assertEqual(
            from_legacy_playlist_reference("track: live.mp3"),
            production_canonical_path(["track: live.mp3"]),
        )
        self.assertEqual(
            from_legacy_playlist_reference("2026: mix/song.mp3"),
            production_canonical_path(["2026: mix", "song.mp3"]),
        )
        self.assertEqual(
            from_legacy_playlist_reference("  song.mp3"),
            production_canonical_path(["  song.mp3"]),
        )
        self.assertEqual(
            from_legacy_playlist_reference("gdrive:Music/song.mp3", known_remotes=("gdrive",)),
            production_canonical_path(["Music", "song.mp3"]),
        )
        self.assertEqual(parse_versioned_path("Music/100%", schema_version=PATH_SCHEMA_LEGACY), "Music/100%25")
        self.assertEqual(parse_versioned_path("%41", schema_version=PATH_SCHEMA_LEGACY), "%2541")
        self.assertEqual(parse_versioned_path("Music\\100%", schema_version=PATH_SCHEMA_LEGACY), "Music/100%25")
        self.assertEqual(parse_versioned_path("Music/100%25", schema_version=PATH_SCHEMA_CANONICAL), "Music/100%25")
        with self.assertRaises(ProductionCanonicalPathError):
            parse_versioned_path("Music/100%", schema_version=PATH_SCHEMA_CANONICAL)
        with self.assertRaises(ProductionCanonicalPathError):
            parse_versioned_path("%41", schema_version=PATH_SCHEMA_CANONICAL)
        with self.assertRaises(ProductionCanonicalPathError):
            parse_versioned_path("a%2fb", schema_version=PATH_SCHEMA_CANONICAL)

    def test_native_boundary_rejects_drive_relative_ads_reserved_and_trailing_forms(self) -> None:
        for segment in ("C:", "C:foo", "foo:ads", "track: live", "CON", "CON.txt", "con.txt", "NUL.tar.gz", "notes.", "notes ", "a/b", "a\\b", "a*b", "\x01"):
            with self.subTest(segment=segment):
                with self.assertRaises(UnsupportedPathError):
                    validate_local_native_segment(segment)
        validate_local_native_segment("track live")
        validate_local_native_segment("\u97f3\u697d")

    def test_safe_join_decodes_before_it_touches_the_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            nested = root / "nested"
            nested.mkdir()
            (nested / "file.txt").write_bytes(b"inside")
            self.assertEqual(safe_join_local(root, "nested/file.txt"), (root / "nested" / "file.txt").resolve())
            for rel_path in ("../outside.txt", "a%2Fb", "CON", "notes.", "C:foo", "foo:ads"):
                with self.subTest(rel_path=rel_path):
                    with self.assertRaises(ProductionCanonicalPathError):
                        safe_join_local(root, rel_path)

    def test_remote_target_decodes_percent_and_rejects_separators(self) -> None:
        self.assertEqual(remote_target("dropbox:", ""), "dropbox:")
        self.assertEqual(remote_target("dropbox:", "Music/100%25"), "dropbox:Music/100%")
        self.assertEqual(remote_target("dropbox:", "track: live"), "dropbox:track: live")
        self.assertEqual(
            remote_target("dropbox:", child_canonical_path("Music", "100%")),
            "dropbox:Music/100%",
        )
        self.assertEqual(child_canonical_path("Music", "a/b"), "Music/a%2Fb")
        self.assertEqual(canonical_basename("Music/100%25"), "100%")
        self.assertEqual(parent_canonical_path("Music/100%25"), "Music")
        self.assertEqual(parent_canonical_path(""), "")
        self.assertEqual(canonical_from_remote_path("dropbox:", "dropbox:Music/100%"), "Music/100%25")
        self.assertEqual(
            canonical_from_remote_path("dropbox:", "dropbox:track: live/song.mp3"),
            production_canonical_path(["track: live", "song.mp3"]),
        )
        self.assertIsNone(canonical_from_remote_path("dropbox:", "gdrive:Music/song.mp3"))
        self.assertIsNone(canonical_from_remote_path("dropbox:", "track: live/song.mp3"))
        self.assertEqual(canonical_from_remote_path("dropbox:SubFolder", "dropbox:SubFolder"), "")
        self.assertEqual(
            canonical_from_remote_path("dropbox:SubFolder/", "dropbox:SubFolder/Music/100%"),
            "Music/100%25",
        )
        self.assertEqual(
            canonical_from_remote_path("dropbox:SubFolder", "dropbox:SubFolder/track: live/song.mp3"),
            production_canonical_path(["track: live", "song.mp3"]),
        )
        self.assertIsNone(canonical_from_remote_path("dropbox:SubFolder", "dropbox:Other/song.mp3"))
        self.assertIsNone(canonical_from_remote_path("dropbox:SubFolder", "gdrive:SubFolder/song.mp3"))
        self.assertEqual(remote_target("dropbox:SubFolder", "Music/100%25"), "dropbox:SubFolder/Music/100%")
        self.assertEqual(decode_rclone_literal_escapes_path(""), "")
        self.assertEqual(decode_rclone_literal_escapes_path("Music/100%25"), "Music/100%25")
        self.assertEqual(decode_rclone_literal_escapes_path("a%2Fb"), "a%2Fb")
        self.assertEqual(decode_rclone_literal_escapes_path("a%5Cb"), "a%5Cb")
        for rel_path in ("a%2Fb", "a%5Cb"):
            with self.subTest(rel_path=rel_path):
                with self.assertRaises(UnsupportedPathError):
                    remote_target("dropbox:", rel_path)
                source = resolve_remote_source("dropbox:", rel_path)
                self.assertEqual(source.status, ResolutionStatus.UNSUPPORTED)
                self.assertIsNone(source.physical_path)
        exact = resolve_remote_source("dropbox:", "Music/100%25")
        self.assertEqual(exact.status, ResolutionStatus.EXACT)
        self.assertEqual(exact.physical_path, "dropbox:Music/100%")
        self.assertEqual(exact.backend, "remote")

    def test_sibling_matcher_is_exact_first_and_fail_closed(self) -> None:
        composed = "caf\u00e9"
        decomposed = "cafe\u0301"
        result = match_sibling_names([composed], [composed, decomposed])
        self.assertEqual(result.exact_matches, {composed: composed})
        self.assertEqual(result.ambiguous, ())
        self.assertEqual(
            match_dropbox_names_to_local_names(["Readme"], ["Readme", "readme"]),
            {"Readme": "Readme"},
        )
        with self.assertRaises(ProductionAmbiguousPathError):
            match_dropbox_names_to_local_names([composed], ["Caf\u00e9", decomposed])
        with self.assertRaises(ProductionAmbiguousPathError):
            match_dropbox_names_to_local_names(["Readme", "README"], ["readme"])
        with self.assertRaises(ProductionAmbiguousPathError):
            match_dropbox_names_to_local_names(["a", "a"], ["a"])
        with self.assertRaises(ProductionAmbiguousPathError):
            match_dropbox_names_to_local_names(["a:b"], ["a_b", "A_b"])
        self.assertEqual(
            production_resolve_legacy_local_name(composed, [decomposed]).status,
            ResolutionStatus.COMPATIBILITY,
        )
        self.assertEqual(
            production_resolve_legacy_local_name(composed, [composed, decomposed]).status,
            ResolutionStatus.EXACT,
        )
        missing = production_resolve_legacy_local_name("absent", ["other"])
        self.assertEqual(missing.status, ResolutionStatus.MISSING)
        self.assertIsNone(missing.local_name)
        ambiguous = production_resolve_legacy_local_name(composed, ["Caf\u00e9", decomposed])
        self.assertEqual(ambiguous.status, ResolutionStatus.AMBIGUOUS)

    def test_local_resolution_reports_exact_compatibility_missing_and_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            music = root / "music"
            music.mkdir()
            exact = music / "dropbox_browser.txt"
            exact.write_bytes(b"exact")
            source = resolve_local_source(root, "music/dropbox_browser.txt")
            self.assertEqual(source.status, ResolutionStatus.EXACT)
            self.assertEqual(source.physical_path, exact)
            nfd_only = music / "cafe\u0301.txt"
            nfd_only.write_bytes(b"nfd")
            if nfd_only.exists() and nfd_only.name == "cafe\u0301.txt":
                compatible = resolve_local_source(root, production_canonical_path(["music", "caf\u00e9.txt"]))
                self.assertEqual(compatible.status, ResolutionStatus.COMPATIBILITY)
                self.assertEqual(compatible.physical_path, nfd_only)
            missing = resolve_local_source(root, "music/missing.txt")
            self.assertEqual(missing.status, ResolutionStatus.MISSING)
            self.assertEqual(missing.physical_path, music / "missing.txt")
            with self.assertRaises(MissingPathError):
                require_local_source(root, "music/missing.txt")
            unsupported = resolve_local_source(root, production_canonical_path(["notes."]))
            self.assertEqual(unsupported.status, ResolutionStatus.UNSUPPORTED)
            self.assertIsNone(unsupported.physical_path)
            with self.assertRaises(UnsupportedPathError):
                resolve_matching_local_path(root, production_canonical_path(["notes."]))

    def test_local_resolution_fail_closed_on_normalization_collision(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            nfc_name = "caf\u00e9"
            nfd_name = "cafe\u0301"
            (root / nfc_name).write_bytes(b"nfc")
            (root / nfd_name).write_bytes(b"nfd")
            on_disk = {child.name for child in root.iterdir()}
            if nfc_name not in on_disk or nfd_name not in on_disk:
                self.skipTest(f"filesystem collapsed normalization variants: {sorted(on_disk)!r}")
            with self.assertRaises(ProductionAmbiguousPathError):
                resolve_local_source(root, production_canonical_path(["Caf\u00e9"]))
            exact = resolve_local_source(root, production_canonical_path([nfc_name]))
            self.assertEqual(exact.status, ResolutionStatus.EXACT)
            self.assertEqual(exact.physical_path, root / nfc_name)


def _photo_record(path: str, *, size: int = 12) -> dict:
    return {
        "path": path,
        "source_path": path,
        "size": size,
        "modified_time": 5.0,
        "status": "no-location",
        "media_kind": "photo",
        "latitude": None,
        "longitude": None,
        "capture_date": None,
        "capture_date_ms": None,
        "listing_date_ms": 5000.0,
        "reason": None,
    }


class PhotoMapLegacyMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        from dropbox_browser import photo_map_cache as photo_map_cache_module

        self._patch = patch.object(
            photo_map_cache_module,
            "CACHE_DIR",
            Path(self._tmp.name) / "PhotoMap",
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_v1_disk_cache_migrates_literal_percent_colon_and_spaces(self) -> None:
        folder = "Photos"
        legacy_paths = [
            "Photos/100%.jpg",
            "Photos/%41.jpg",
            "Photos/track: live.jpg",
            "Photos/song.jpg ",
        ]
        payload = {
            "schema_version": 1,
            "folder": "Photos",
            "entries": {path: _photo_record(path, size=index + 1) for index, path in enumerate(legacy_paths)},
        }
        cache_path = _cache_file_path(folder)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload), encoding="utf-8")

        records = PhotoMapCache().read(folder)
        migrated = {record["path"]: record["size"] for record in records}
        self.assertEqual(
            migrated,
            {
                "Photos/100%25.jpg": 1,
                "Photos/%2541.jpg": 2,
                "Photos/track: live.jpg": 3,
                "Photos/song.jpg ": 4,
            },
        )
        self.assertNotIn("Photos/A.jpg", migrated)
        self.assertNotIn("Photos/song.jpg", migrated)

        canonical = "Photos/100%25.jpg"
        key = photo_map_cache_key(canonical, 12, 5.0)
        cache_path.write_text(
            json.dumps({
                "schema_version": 2,
                "folder": folder,
                "entries": {key: _photo_record(canonical)},
            }),
            encoding="utf-8",
        )
        reread = PhotoMapCache().read(folder)
        self.assertEqual([record["path"] for record in reread], [canonical])
