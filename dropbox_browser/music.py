"""Music player endpoint helpers."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs

from .errors import BrowserError
from .media_library import build_recursive_library_payload
from .paths import http_path_param


MUSIC_ENDPOINT_PREFIX = "/music/endpoints/"
SUPPORTED_AUDIO_EXTENSIONS = (
    ".mp3",
    ".m4a",
    ".m4b",
    ".aac",
    ".wav",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
)


def _library_endpoint(app: Any, params: dict[str, list[str]]) -> tuple[HTTPStatus, dict]:
    raw_backend = params.get("backend", [""])[0].strip() if "backend" in params else ""
    backend_id = raw_backend or None
    active_only = params.get("active_only", [""])[0].strip().lower() in {"1", "true", "yes"}
    path_remote = app.remote
    registry = getattr(app, "backend_registry", None)
    if registry is not None:
        adapter = registry.get(backend_id) if backend_id is not None else registry.default_backend
        path_remote = None if adapter.is_local else adapter.root
    root_rel_path = http_path_param(params, remote=path_remote)
    payload = build_recursive_library_payload(
        app,
        rel_path=root_rel_path,
        backend_id=backend_id,
        active_only=active_only,
        supported_extensions=SUPPORTED_AUDIO_EXTENSIONS,
        id_prefix="song",
        include_songs_key=True,
        include_items_key=True,
    )
    return HTTPStatus.OK, payload


def handle_music_get(app: Any, path: str, query: str) -> tuple[HTTPStatus, dict]:
    """Return the JSON response for a music GET endpoint."""
    endpoint = path.removeprefix(MUSIC_ENDPOINT_PREFIX)
    params = parse_qs(query, keep_blank_values=True)

    if endpoint == "library":
        return _library_endpoint(app, params)

    if endpoint == "status":
        return HTTPStatus.OK, {
            "status": "ok",
            "supported_extensions": list(SUPPORTED_AUDIO_EXTENSIONS),
            "endpoint_root": MUSIC_ENDPOINT_PREFIX.rstrip("/"),
            "query_keys": sorted(params),
        }

    raise BrowserError(HTTPStatus.NOT_FOUND, "Music endpoint not found.")
