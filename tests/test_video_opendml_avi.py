from __future__ import annotations

import json
import struct
import subprocess
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser import video as video_module
from dropbox_browser.config import load_app_config, load_video_tools_config
from dropbox_browser.read_resolver import ReadRequestContext

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer


class LatencyCountingRclone(SimulatedRclone):
    """SimulatedRclone with configurable per-call latency and counters."""

    def __init__(
        self,
        *args: object,
        lsjson_delay: float = 0.0,
        cat_delay: float = 0.0,
        **kwargs: object,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.lsjson_delay = float(lsjson_delay)
        self.cat_delay = float(cat_delay)
        self.lsjson_count = 0
        self.cat_count = 0

    def reset_counts(self) -> None:
        with self._lock:
            self.lsjson_count = 0
            self.cat_count = 0

    def lsjson(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
        with self._lock:
            self.lsjson_count += 1
        if self.lsjson_delay > 0:
            time.sleep(self.lsjson_delay)
        return super().lsjson(*args, **kwargs)

    def stat(self, *args: object, **kwargs: object) -> dict[str, object]:
        with self._lock:
            self.lsjson_count += 1
        if self.lsjson_delay > 0:
            time.sleep(self.lsjson_delay)
        return super().stat(*args, **kwargs)

    def open_cat(
        self,
        target: str,
        offset: int | None = None,
        count: int | None = None,
        extra_args: object = (),
    ):
        del extra_args
        with self._lock:
            self.cat_count += 1
        if self.cat_delay > 0:
            time.sleep(self.cat_delay)
        return super().open_cat(target, offset=offset, count=count)


def _parse_riff_chunks(buf: bytes, start: int, end: int) -> list[tuple[bytes, int, int, bytes]]:
    pos = start
    out: list[tuple[bytes, int, int, bytes]] = []
    while pos + 8 <= end:
        cid = buf[pos : pos + 4]
        sz = struct.unpack_from("<I", buf, pos + 4)[0]
        data_start = pos + 8
        data_end = min(end, data_start + sz)
        out.append((cid, pos, sz, buf[data_start:data_end]))
        pos = data_start + sz + (sz & 1)
    return out


def _build_riff_chunk(cid: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if (len(payload) & 1) else b""
    return cid + struct.pack("<I", len(payload)) + payload + pad


def _build_riff_list(list_type: bytes, body: bytes) -> bytes:
    return _build_riff_chunk(b"LIST", list_type + body)


def generate_synthetic_opendml_avi(
    ffmpeg_exe: Path,
    output_path: Path,
    *,
    duration_seconds: int = 12,
    num_subindexes: int = 6,
    spacer_bytes: int = 1_200_000,
) -> Path:
    """Generate a valid OpenDML AVI with multiple scattered ix00/ix01 sub-indexes.

    Reproduces AVI-Mux GUI OpenDML files where libavformat/avidec.c reads an
    `indx` superindex per stream and ping-pongs back and forth between the
    leading header superindex entries and each sub-index chunk (~25 seeks / 27
    HTTP range requests for 2 streams x 6 sub-indexes).
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    base_avi = output_path.with_suffix(".base.avi")
    cmd = [
        str(ffmpeg_exe),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=320x240:rate=15:duration={duration_seconds}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_seconds}",
        "-c:v",
        "mpeg4",
        "-bf",
        "2",
        "-g",
        "30",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "mp2",
        "-b:a",
        "64k",
        str(base_avi),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0 or not base_avi.is_file():
        raise RuntimeError(f"Failed to generate base AVI: {proc.stderr}")

    raw = base_avi.read_bytes()
    base_avi.unlink(missing_ok=True)
    assert raw[:4] == b"RIFF" and raw[8:12] == b"AVI "
    top_chunks = _parse_riff_chunks(raw, 12, len(raw))
    hdrl_body: bytes | None = None
    movi_chunks: list[tuple[bytes, bytes]] = []
    idx1_flags: dict[int, int] = {}
    for cid, _pos, _sz, data in top_chunks:
        if cid == b"LIST" and data[:4] == b"hdrl":
            hdrl_body = data[4:]
        elif cid == b"LIST" and data[:4] == b"movi":
            for mcid, _mpos, _msz, mdata in _parse_riff_chunks(data, 4, len(data)):
                movi_chunks.append((mcid, mdata))
        elif cid == b"idx1":
            k = 0
            for off in range(0, len(data) - 15, 16):
                _ic, fl, _ioff, _isz = struct.unpack_from("<4sIII", data, off)
                idx1_flags[k] = fl
                k += 1
    assert hdrl_body is not None and movi_chunks

    def make_superindex(chunk_id: bytes, entries: list[tuple[int, int, int]]) -> bytes:
        hdr = struct.pack("<HBBI4s3I", 4, 0, 0, len(entries), chunk_id, 0, 0, 0)
        body = b"".join(struct.pack("<QII", off, sz, dur) for off, sz, dur in entries)
        return _build_riff_chunk(b"indx", hdr + body)

    def make_std_index(ix_id: bytes, chunk_id: bytes, base_off: int, entries: list[tuple[int, int]]) -> bytes:
        hdr = struct.pack("<HBBI4sQI", 2, 0, 1, len(entries), chunk_id, base_off, 0)
        body = b"".join(struct.pack("<II", rel_off, sz_flags) for rel_off, sz_flags in entries)
        return _build_riff_chunk(ix_id, hdr + body)

    def rebuild_hdrl(v_indx: bytes, a_indx: bytes) -> bytes:
        parts: list[bytes] = []
        strl_idx = 0
        assert hdrl_body is not None
        for cid, _pos, _sz, data in _parse_riff_chunks(hdrl_body, 0, len(hdrl_body)):
            if cid == b"LIST" and data[:4] == b"strl":
                inner = data[4:]
                if strl_idx == 0:
                    inner = inner + v_indx
                elif strl_idx == 1:
                    inner = inner + a_indx
                strl_idx += 1
                parts.append(_build_riff_list(b"strl", inner))
            elif cid == b"JUNK":
                continue
            else:
                parts.append(_build_riff_chunk(cid, data))
        return _build_riff_list(b"hdrl", b"".join(parts))

    placeholder_v = make_superindex(b"00dc", [(0, 0, 0)] * num_subindexes)
    placeholder_a = make_superindex(b"01wb", [(0, 0, 0)] * num_subindexes)
    placeholder_hdrl = rebuild_hdrl(placeholder_v, placeholder_a)
    movi_prefix = b"RIFF" + struct.pack("<I", 0) + b"AVI " + placeholder_hdrl + b"LIST" + struct.pack("<I", 0) + b"movi"
    movi_data_base = len(movi_prefix)

    # Put the first ~50% of media packets in bucket 0 (contiguous, like the first
    # RIFF segment of a real OpenDML AVI) and spread the remainder across buckets 1..N-1.
    # avidec still reads all N ix00 + N ix01 superindex entries (~25 seeks) on open.
    buckets: list[list[tuple[bytes, bytes, bool]]] = [[] for _ in range(num_subindexes)]
    first_bucket_cut = len(movi_chunks) // 2 if num_subindexes > 1 else len(movi_chunks)
    rest_count = max(1, len(movi_chunks) - first_bucket_cut)
    for idx, (mcid, mdata) in enumerate(movi_chunks):
        if idx < first_bucket_cut or num_subindexes <= 1:
            bucket_idx = 0
        else:
            bucket_idx = 1 + min(
                num_subindexes - 2,
                ((idx - first_bucket_cut) * (num_subindexes - 1)) // rest_count,
            )
        is_kf = bool(idx1_flags.get(idx, 0x10) & 0x10)
        buckets[bucket_idx].append((mcid, mdata, is_kf))

    movi_buf = bytearray()
    v_super_entries: list[tuple[int, int, int]] = []
    a_super_entries: list[tuple[int, int, int]] = []
    spacer_chunk = _build_riff_chunk(b"JUNK", b"\x00" * spacer_bytes)
    pair_gap_chunk = _build_riff_chunk(b"JUNK", b"\x00" * 65536)

    for bucket in buckets:
        v_entries: list[tuple[int, int]] = []
        a_entries: list[tuple[int, int]] = []
        for mcid, mdata, is_kf in bucket:
            chunk_file_off = movi_data_base + len(movi_buf)
            data_rel_off = (chunk_file_off + 8) - movi_data_base
            sz_field = len(mdata) | (0 if is_kf else 0x80000000)
            movi_buf.extend(_build_riff_chunk(mcid, mdata))
            if mcid == b"00dc":
                v_entries.append((data_rel_off, sz_field))
            elif mcid == b"01wb":
                a_entries.append((data_rel_off, sz_field))
        movi_buf.extend(spacer_chunk)
        ix00_off = movi_data_base + len(movi_buf)
        ix00_chunk = make_std_index(b"ix00", b"00dc", movi_data_base, v_entries)
        movi_buf.extend(ix00_chunk)
        v_super_entries.append((ix00_off, len(ix00_chunk), len(v_entries)))
        # Realistic gap (~64 KiB) between ix00 and ix01 (like ~120 KiB ix00 in long AVIs)
        movi_buf.extend(pair_gap_chunk)
        ix01_off = movi_data_base + len(movi_buf)
        ix01_chunk = make_std_index(b"ix01", b"01wb", movi_data_base, a_entries)
        movi_buf.extend(ix01_chunk)
        a_super_entries.append((ix01_off, len(ix01_chunk), len(a_entries)))

    real_v = make_superindex(b"00dc", v_super_entries)
    real_a = make_superindex(b"01wb", a_super_entries)
    final_hdrl = rebuild_hdrl(real_v, real_a)
    assert len(final_hdrl) == len(placeholder_hdrl)

    movi_list = _build_riff_list(b"movi", bytes(movi_buf))
    riff_body = b"AVI " + final_hdrl + movi_list
    out_bytes = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    output_path.write_bytes(out_bytes)
    return output_path


class VideoOpenDmlAviTests(AppTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        tools = load_video_tools_config(load_app_config())
        if tools.ffmpeg_exe is None or tools.ffprobe_exe is None:
            raise unittest.SkipTest("ffmpeg/ffprobe unavailable")
        cls.ffmpeg_exe = tools.ffmpeg_exe
        cls.ffprobe_exe = tools.ffprobe_exe

    def _make_server(
        self,
        files_by_name: dict[str, Path],
        *,
        lsjson_delay: float = 0.0,
        cat_delay: float = 0.0,
        mod_time: str = "2026-12-27T00:00:00Z",
    ) -> tuple[TestServer, object, LatencyCountingRclone, dict[str, str]]:
        rclone_files: dict[str, bytes] = {}
        listing_items: list[dict[str, object]] = []
        lsjson_responses: dict[str, list[SimulatedLsjsonResponse]] = {}
        versions_by_name: dict[str, str] = {}
        for name, path in files_by_name.items():
            data = path.read_bytes()
            rclone_files[f"dropbox:{name}"] = data
            item = {
                "Path": name,
                "Name": name,
                "Size": len(data),
                "IsDir": False,
                "MimeType": "video/x-msvideo",
                "ModTime": mod_time,
                "ID": f"id:{name}",
            }
            listing_items.append(item)
            lsjson_responses[f"dropbox:{name}"] = [SimulatedLsjsonResponse(items=[item])]
        lsjson_responses["dropbox:"] = [SimulatedLsjsonResponse(items=listing_items)]
        rclone = LatencyCountingRclone(
            lsjson_responses=lsjson_responses,
            cat_data=rclone_files,
            lsjson_delay=lsjson_delay,
            cat_delay=cat_delay,
        )
        tools = load_video_tools_config(load_app_config())
        app = self._build_app(rclone, local_root=None, video_tools_config=tools)
        for name in files_by_name:
            resolved = app.resolve_read_source(
                ReadRequestContext(rel_path=name, requested_backend_id="dropbox")
            )
            versions_by_name[name] = resolved.source_version
        rclone.reset_counts()
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server, app, rclone, versions_by_name

    def _http_json(self, url: str, *, data: bytes | None = None) -> tuple[int, dict[str, object]]:
        req = Request(url, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body)
            except Exception:
                return exc.code, {"raw": body}

    def test_cold_opendml_avi_session_does_not_timeout_from_superindex_seek_storm(self) -> None:
        """Repro for Conan S08E19-E20 OpenDML AVI hang: 25 superindex seeks exceed HLS ready timeout.

        Without remote byte-range caching, ffmpeg issues ~27 sequential HTTP 206 range requests
        (14 inside the leading header + 6 ix00/ix01 sub-index pairs). With realistic remote
        per-range latency, this exceeds the HLS ready timeout and fails with HTTP 502.
        """
        avi_path = generate_synthetic_opendml_avi(
            self.ffmpeg_exe,
            self.temp_dir / "opendml_double_ep.avi",
            duration_seconds=12,
            num_subindexes=6,
            spacer_bytes=1_200_000,
        )
        server, _app, rclone, versions = self._make_server(
            {"opendml_double_ep.avi": avi_path},
            cat_delay=0.35,
        )
        base = server.base_url
        pinned_version = versions["opendml_double_ep.avi"]

        # With cat_delay=0.35s, 27 uncached range calls take ~9.5s (> 6.0s timeout -> 502).
        # With byte-range window caching, cold startup needs only ~7 upstream calls (~2.5s).
        with patch.object(video_module, "HLS_READY_TIMEOUT_SECONDS", 6.0):
            started = time.monotonic()
            body = urlencode(
                {
                    "path": "opendml_double_ep.avi",
                    "path_schema": "2",
                    "backend": "dropbox",
                    "pinned_backend": "dropbox",
                    "pinned_version": pinned_version,
                    "start_time_seconds": "0",
                }
            ).encode("utf-8")
            status, payload = self._http_json(f"{base}/video/endpoints/session", data=body)
            elapsed = time.monotonic() - started

        self.assertEqual(
            status,
            HTTPStatus.OK,
            f"Cold OpenDML AVI session failed in {elapsed:.2f}s (cat_count={rclone.cat_count}): {payload}",
        )
        self.assertLessEqual(
            rclone.cat_count,
            12,
            f"Expected byte-range cache to collapse OpenDML header & paired ix00/ix01 seeks (got {rclone.cat_count})",
        )
        self.assertGreater(float(payload.get("encoded_media_end_seconds") or 0.0), 0.0)

        # Clean up active session.
        self._http_json(
            f"{base}/video/endpoints/session/stop",
            data=urlencode({"id": str(payload["session_id"])}).encode("utf-8"),
        )

    def test_opendml_avi_probe_warms_session_start_and_mid_file_seek(self) -> None:
        """Probe -> session start -> mid-file seek should reuse cached OpenDML index windows."""
        avi_path = generate_synthetic_opendml_avi(
            self.ffmpeg_exe,
            self.temp_dir / "opendml_probe_seek.avi",
            duration_seconds=12,
            num_subindexes=6,
            spacer_bytes=1_200_000,
        )
        server, _app, rclone, versions = self._make_server(
            {"opendml_probe_seek.avi": avi_path},
            cat_delay=0.25,
        )
        base = server.base_url
        pinned_version = versions["opendml_probe_seek.avi"]

        # 1. Probe (force direct range probe like live rclone serve http does)
        q = urlencode(
            {
                "path": "opendml_probe_seek.avi",
                "path_schema": "2",
                "backend": "dropbox",
            }
        )
        with patch.object(rclone, "ensure_http_serve_ready", return_value=True, create=True):
            p_status, p_payload = self._http_json(f"{base}/video/endpoints/probe?{q}")
        self.assertEqual(p_status, HTTPStatus.OK, p_payload)
        self.assertGreater(float(p_payload.get("duration_seconds") or 0.0), 10.0)
        self.assertLessEqual(
            rclone.cat_count,
            9,
            f"OpenDML AVI probe made too many upstream range reads (got {rclone.cat_count})",
        )

        # 2. Session start at t=0 should hit the warm range cache for all 25 OpenDML seeks.
        rclone.reset_counts()
        started = time.monotonic()
        s_body = urlencode(
            {
                "path": "opendml_probe_seek.avi",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "start_time_seconds": "0",
            }
        ).encode("utf-8")
        s_status, s_payload = self._http_json(f"{base}/video/endpoints/session", data=s_body)
        s_elapsed = time.monotonic() - started
        self.assertEqual(s_status, HTTPStatus.OK, s_payload)
        self.assertLessEqual(
            rclone.cat_count,
            5,
            f"Session start after probe should reuse cached OpenDML index windows (got {rclone.cat_count} calls in {s_elapsed:.2f}s)",
        )
        self.assertLess(s_elapsed, 3.0)
        self._http_json(
            f"{base}/video/endpoints/session/stop",
            data=urlencode({"id": str(s_payload["session_id"])}).encode("utf-8"),
        )

        # 3. Mid-file seek at t=8s should also reuse cached OpenDML index windows.
        rclone.reset_counts()
        seek_body = urlencode(
            {
                "path": "opendml_probe_seek.avi",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "start_time_seconds": "8.0",
            }
        ).encode("utf-8")
        k_status, k_payload = self._http_json(f"{base}/video/endpoints/session", data=seek_body)
        self.assertEqual(k_status, HTTPStatus.OK, k_payload)
        self.assertLessEqual(
            rclone.cat_count,
            4,
            f"Mid-file seek should reuse cached OpenDML index windows (got {rclone.cat_count} calls)",
        )
        self.assertGreater(float(k_payload.get("encoded_media_end_seconds") or 0.0), 0.0)
        self._http_json(
            f"{base}/video/endpoints/session/stop",
            data=urlencode({"id": str(k_payload["session_id"])}).encode("utf-8"),
        )

    def test_remote_range_cache_isolates_versions_and_enforces_lru_cap(self) -> None:
        """Cached remote byte windows must never serve stale bytes after a version change."""
        from dropbox_browser.remote_range_cache import RemoteRangeCache

        cache = RemoteRangeCache(window_bytes=128 * 1024, max_total_bytes=256 * 1024, ttl_seconds=60.0)
        k_v1 = ("dropbox:ep.avi", "ver-1", 1_000_000)
        k_v2 = ("dropbox:ep.avi", "ver-2", 1_000_000)

        cache.put_window(k_v1, 0, b"A" * (128 * 1024))
        self.assertEqual(cache.get_slice(k_v1, 260, 16), b"A" * 16)
        self.assertIsNone(cache.get_slice(k_v2, 260, 16))

        # Inserting two more 128 KiB windows evicts the oldest window to stay <= 256 KiB.
        cache.put_window(k_v2, 0, b"B" * (128 * 1024))
        cache.put_window(k_v2, 500_000, b"C" * (128 * 1024))
        self.assertLessEqual(cache.total_bytes(), 256 * 1024)
        self.assertIsNone(cache.get_slice(k_v1, 0, 16))
        self.assertEqual(cache.get_slice(k_v2, 500_010, 8), b"C" * 8)

    def test_http_file_endpoint_serves_updated_bytes_when_source_version_changes(self) -> None:
        """Updating a remote file's ModTime/version must bypass old cached byte windows."""
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        v1_path = self.temp_dir / "ver1.bin"
        v1_path.write_bytes(b"V1-HEADER-" + (b"1" * 1024))
        server, app, rclone, _versions = self._make_server(
            {"ver.bin": v1_path},
            mod_time="2026-12-27T00:00:00Z",
        )
        base = server.base_url

        req1 = Request(f"{base}/file?path=ver.bin", headers={"Range": "bytes=0-15"})
        with urlopen(req1, timeout=5) as resp:
            self.assertEqual(resp.read(), b"V1-HEADER-111111")
        self.assertEqual(rclone.cat_count, 1)

        # Second identical request hits RAM cache (no new open_cat).
        req2 = Request(f"{base}/file?path=ver.bin", headers={"Range": "bytes=3-9"})
        with urlopen(req2, timeout=5) as resp:
            self.assertEqual(resp.read(), b"HEADER-")
        self.assertEqual(rclone.cat_count, 1)

        # Now update remote file content + ModTime (new source_version) and clear listing cache.
        v2_bytes = b"V2-NEWDAT-" + (b"2" * 1024)
        rclone.cat_data["dropbox:ver.bin"] = v2_bytes
        v2_item = {
            "Path": "ver.bin",
            "Name": "ver.bin",
            "Size": len(v2_bytes),
            "IsDir": False,
            "MimeType": "application/octet-stream",
            "ModTime": "2026-12-27T01:00:00Z",
            "ID": "id:ver.bin",
        }
        rclone._responses["dropbox:ver.bin"] = [SimulatedLsjsonResponse(items=[v2_item])]
        rclone._responses["dropbox:"] = [SimulatedLsjsonResponse(items=[v2_item])]
        app.invalidate_backend_cache("dropbox", "", recursive=True)

        req3 = Request(f"{base}/file?path=ver.bin", headers={"Range": "bytes=0-15"})
        with urlopen(req3, timeout=5) as resp:
            self.assertEqual(resp.read(), b"V2-NEWDAT-222222")
        self.assertEqual(rclone.cat_count, 2)


if __name__ == "__main__":
    unittest.main()
