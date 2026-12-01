"""Round-trip fixtures for the Phase 0 canonical path contract.

Production ``clean_rel_path`` is unchanged. Expected failures are the intended
contract where that function still differs, and they belong to Phase 0a.1.
"""
from __future__ import annotations

import unittest
import unicodedata

from dropbox_browser.paths import clean_rel_path
from dropbox_browser.windows_names import match_dropbox_names_to_local_names

try:
    from tests.canonical_path_contract import (
        AmbiguousPathError,
        CanonicalPathError,
        canonical_path,
        comparison_key,
        decode_segment,
        encode_segment,
        from_http_query_value,
        from_legacy_cleaned_path,
        from_playlist_reference,
        logical_segments,
        resolve_exact,
        resolve_legacy_local_name,
    )
except ImportError:
    from canonical_path_contract import (  # type: ignore
        AmbiguousPathError,
        CanonicalPathError,
        canonical_path,
        comparison_key,
        decode_segment,
        encode_segment,
        from_http_query_value,
        from_legacy_cleaned_path,
        from_playlist_reference,
        logical_segments,
        resolve_exact,
        resolve_legacy_local_name,
    )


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
        self.assertEqual(resolve_exact([composed, decomposed], composed), composed)
        with self.assertRaises(AmbiguousPathError):
            resolve_exact([composed, composed], composed)
        self.assertEqual(resolve_legacy_local_name("caf\u00e9", ["cafe\u0301"]), "cafe\u0301")
        self.assertEqual(resolve_legacy_local_name("caf\u00e9", ["caf\u00e9", "cafe\u0301"]), "caf\u00e9")
        with self.assertRaises(AmbiguousPathError):
            resolve_legacy_local_name("caf\u00e9", ["Caf\u00e9", "cafe\u0301"])
        with self.assertRaises(AmbiguousPathError):
            resolve_legacy_local_name("Readme", ["readme", "README"])
        self.assertEqual(resolve_legacy_local_name("a?b", ["a\uff1fb"]), "a\uff1fb")
        self.assertNotEqual(unicodedata.normalize("NFC", "cafe\u0301"), "cafe\u0301")


class ProductionDivergenceTests(unittest.TestCase):
    @unittest.expectedFailure
    def test_clean_rel_path_keeps_a_backslash_inside_a_name(self) -> None:
        self.assertEqual(clean_rel_path("a\\b"), "a\\b")

    @unittest.expectedFailure
    def test_clean_rel_path_does_not_percent_decode_again(self) -> None:
        self.assertEqual(clean_rel_path("a%2Fb"), "a%2Fb")
        self.assertEqual(clean_rel_path("100%25"), "100%25")

    @unittest.expectedFailure
    def test_production_matcher_fails_closed_when_normalization_collides(self) -> None:
        with self.assertRaises(AmbiguousPathError):
            match_dropbox_names_to_local_names(["caf\u00e9"], ["Caf\u00e9", "cafe\u0301"])
