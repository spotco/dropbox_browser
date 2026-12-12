"""Validated backend registry, capabilities, and generic local/rclone adapters.

Phase 1 contract:
- Stable configured backend IDs identify backend instances, never untrusted raw
  rclone targets or arbitrary filesystem paths.
- Legacy ``--remote``, ``--local-root``, ``DropboxFolder``, and ``RCloneConfig``
  adapt seamlessly into a default ``dropbox`` + optional ``local`` registry.
- Public metadata exposed to the frontend/API contains only safe descriptors
  and capabilities — never local paths, rclone config paths, or secrets.
- Path mapping delegates exclusively to the Phase 0a canonical path boundary
  (``safe_join_local``, ``remote_target``, ``resolve_local_source``).
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from http import HTTPStatus
import os
from pathlib import Path
import re
from typing import Any, Callable, Literal, Mapping
from urllib.parse import quote

from .errors import BrowserError
from .namekeys import filename_compare_key
from .paths import (
    CanonicalPathError,
    logical_segments,
    parent_canonical_path,
    remote_target,
    safe_join_local,
)

BackendType = Literal["local", "rclone"]

_BACKEND_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RCLONE_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")


class BackendConfigError(BrowserError, ValueError):
    """Invalid backend registry configuration or malformed backend identifier."""

    def __init__(self, message: str, *, code: str = "invalid_backend") -> None:
        super().__init__(HTTPStatus.BAD_REQUEST, message, {"code": code})
        self.code = code


class UnknownBackendError(BackendConfigError):
    """Requested backend ID is not registered."""

    def __init__(self, backend_id: str) -> None:
        super().__init__(f"Unknown backend: {backend_id!r}.", code="unknown_backend")


def validate_backend_id(raw: Any) -> str:
    """Validate one stable configured backend instance ID."""
    if not isinstance(raw, str):
        raise BackendConfigError("Backend ID must be a string.")
    backend_id = raw.strip()
    if not backend_id or not _BACKEND_ID_RE.match(backend_id):
        raise BackendConfigError(
            f"Invalid backend ID {raw!r}: must match ^[a-z0-9][a-z0-9_-]{{0,31}}$."
        )
    return backend_id


def validate_rclone_root(raw: Any) -> str:
    """Validate and normalize an rclone backend root (e.g. ``dropbox:`` or ``gdrive:Sub``)."""
    if not isinstance(raw, str):
        raise BackendConfigError("Rclone backend Root must be a string.")
    text = raw.strip()
    if not text or ":" not in text:
        raise BackendConfigError(f"Rclone backend Root must include a remote name and ':': {raw!r}.")
    if "\\" in text or "\x00" in text:
        raise BackendConfigError(f"Rclone backend Root contains forbidden characters: {raw!r}.")
    remote_name, subpath = text.split(":", 1)
    if not _RCLONE_REMOTE_NAME_RE.match(remote_name):
        raise BackendConfigError(f"Invalid rclone remote name in Root: {raw!r}.")
    subpath_clean = subpath.strip("/")
    if not subpath_clean:
        return f"{remote_name}:"
    parts = subpath_clean.split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            raise BackendConfigError(f"Rclone backend Root contains traversal or empty segment: {raw!r}.")
    return f"{remote_name}:{'/'.join(parts)}"


def validate_local_root(raw: str | Path, *, base_dir: Path | None = None) -> Path:
    """Validate and resolve a configured local backend root path."""
    if isinstance(raw, Path):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise BackendConfigError("Local backend Root must be a path string.")
    if not text or "\x00" in text:
        raise BackendConfigError("Local backend Root must be a non-empty path.")
    expanded = os.path.expandvars(text)
    candidate = Path(expanded).expanduser()
    if not candidate.is_absolute() and base_dir is not None:
        candidate = base_dir / candidate
    return candidate.resolve()


@dataclass(frozen=True)
class BackendCapabilities:
    """Explicit backend capability model used by transport, caches, and UI."""

    readable: bool = True
    writable: bool = True
    supports_ranges: bool = True
    supports_empty_dirs: bool = True
    supports_server_side_copy: bool = False
    hash_algorithms: tuple[str, ...] = ()
    case_sensitive: bool | None = None
    allows_duplicate_names: bool = False
    encoding: str = "default"
    skip_native_docs: bool = False
    skip_shortcuts: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "readable": self.readable,
            "writable": self.writable,
            "supports_ranges": self.supports_ranges,
            "supports_empty_dirs": self.supports_empty_dirs,
            "supports_server_side_copy": self.supports_server_side_copy,
            "hash_algorithms": list(self.hash_algorithms),
            "case_sensitive": self.case_sensitive,
            "allows_duplicate_names": self.allows_duplicate_names,
            "encoding": self.encoding,
            "skip_native_docs": self.skip_native_docs,
            "skip_shortcuts": self.skip_shortcuts,
        }


def _default_capabilities_for(backend_id: str, backend_type: BackendType, root: str) -> BackendCapabilities:
    if backend_type == "local":
        return BackendCapabilities(
            readable=True,
            writable=True,
            supports_ranges=True,
            supports_empty_dirs=True,
            supports_server_side_copy=False,
            hash_algorithms=("md5", "sha1", "sha256"),
            case_sensitive=None,
            allows_duplicate_names=False,
            encoding="native",
        )
    remote_prefix = root.split(":", 1)[0].casefold()
    if backend_id == "dropbox" or remote_prefix == "dropbox":
        return BackendCapabilities(
            readable=True,
            writable=True,
            supports_ranges=True,
            supports_empty_dirs=True,
            supports_server_side_copy=True,
            hash_algorithms=("dropbox",),
            case_sensitive=False,
            allows_duplicate_names=False,
            encoding="dropbox",
        )
    if backend_id in {"gdrive", "drive"} or remote_prefix in {"gdrive", "drive"}:
        return BackendCapabilities(
            readable=True,
            writable=True,
            supports_ranges=True,
            supports_empty_dirs=True,
            supports_server_side_copy=True,
            hash_algorithms=("md5", "sha1", "sha256"),
            case_sensitive=True,
            allows_duplicate_names=True,
            encoding="drive",
            skip_native_docs=True,
            skip_shortcuts=True,
        )
    return BackendCapabilities(
        readable=True,
        writable=True,
        supports_ranges=True,
        supports_empty_dirs=True,
        supports_server_side_copy=False,
        hash_algorithms=(),
        case_sensitive=None,
        allows_duplicate_names=False,
        encoding="default",
    )


def _merge_capabilities(base: BackendCapabilities, raw: Any) -> BackendCapabilities:
    if raw is None:
        return base
    if not isinstance(raw, dict):
        raise BackendConfigError("Backend Capabilities must be an object.")
    hashes = base.hash_algorithms
    if "HashAlgorithms" in raw or "hash_algorithms" in raw:
        raw_hashes = raw.get("HashAlgorithms", raw.get("hash_algorithms"))
        if not isinstance(raw_hashes, list) or not all(isinstance(h, str) and h.strip() for h in raw_hashes):
            raise BackendConfigError("Capabilities.HashAlgorithms must be a list of non-empty strings.")
        hashes = tuple(h.strip().lower() for h in raw_hashes)

    def _bool_opt(pascal: str, snake: str, default: bool) -> bool:
        if pascal in raw:
            value = raw[pascal]
        elif snake in raw:
            value = raw[snake]
        else:
            return default
        if not isinstance(value, bool):
            raise BackendConfigError(f"Capability {pascal!r} must be a boolean.")
        return value

    case_sensitive = base.case_sensitive
    if "CaseSensitive" in raw:
        val = raw["CaseSensitive"]
        if val is not None and not isinstance(val, bool):
            raise BackendConfigError("Capability 'CaseSensitive' must be a boolean or null.")
        case_sensitive = val
    elif "case_sensitive" in raw:
        val = raw["case_sensitive"]
        if val is not None and not isinstance(val, bool):
            raise BackendConfigError("Capability 'case_sensitive' must be a boolean or null.")
        case_sensitive = val

    encoding = str(raw.get("Encoding", raw.get("encoding", base.encoding)) or base.encoding).strip() or base.encoding
    return BackendCapabilities(
        readable=_bool_opt("Readable", "readable", base.readable),
        writable=_bool_opt("Writable", "writable", base.writable),
        supports_ranges=_bool_opt("SupportsRanges", "supports_ranges", base.supports_ranges),
        supports_empty_dirs=_bool_opt("SupportsEmptyDirs", "supports_empty_dirs", base.supports_empty_dirs),
        supports_server_side_copy=_bool_opt(
            "SupportsServerSideCopy", "supports_server_side_copy", base.supports_server_side_copy
        ),
        hash_algorithms=hashes,
        case_sensitive=case_sensitive,
        allows_duplicate_names=_bool_opt(
            "AllowsDuplicateNames", "allows_duplicate_names", base.allows_duplicate_names
        ),
        encoding=encoding,
        skip_native_docs=_bool_opt("SkipNativeDocs", "skip_native_docs", base.skip_native_docs),
        skip_shortcuts=_bool_opt("SkipShortcuts", "skip_shortcuts", base.skip_shortcuts),
    )


def _backend_fingerprint(
    backend_id: str,
    backend_type: BackendType,
    root: str,
    encoding: str,
    *,
    skip_native_docs: bool = False,
    skip_shortcuts: bool = False,
) -> str:
    payload = (
        f"{backend_id}\x00{backend_type}\x00{root}\x00{encoding}\x00"
        f"{int(bool(skip_native_docs))}\x00{int(bool(skip_shortcuts))}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _default_short_label(backend_id: str, label: str) -> str:
    if backend_id == "local":
        return "L"
    if backend_id == "dropbox":
        return "D"
    if backend_id in {"gdrive", "drive"}:
        return "G"
    source = (label or backend_id).strip()
    return (source[:1] or "?").upper()


@dataclass(frozen=True)
class BackendConfig:
    """Validated immutable configuration of one registered backend instance."""

    backend_id: str
    backend_type: BackendType
    label: str
    short_label: str
    root: str
    capabilities: BackendCapabilities
    fingerprint: str

    @property
    def is_local(self) -> bool:
        return self.backend_type == "local"

    @property
    def cache_namespace(self) -> str:
        return f"{self.backend_id}:{self.fingerprint}"

    def to_public_dict(self, *, is_default: bool = False) -> dict[str, Any]:
        return {
            "id": self.backend_id,
            "type": self.backend_type,
            "label": self.label,
            "short_label": self.short_label,
            "is_local": self.is_local,
            "is_default": is_default,
            "capabilities": self.capabilities.to_public_dict(),
        }


class BaseBackendAdapter:
    """Common interface for registered storage backend adapters."""

    def __init__(self, config: BackendConfig) -> None:
        self.config = config

    @property
    def backend_id(self) -> str:
        return self.config.backend_id

    @property
    def backend_type(self) -> BackendType:
        return self.config.backend_type

    @property
    def label(self) -> str:
        return self.config.label

    @property
    def short_label(self) -> str:
        return self.config.short_label

    @property
    def root(self) -> str:
        return self.config.root

    @property
    def capabilities(self) -> BackendCapabilities:
        return self.config.capabilities

    @property
    def fingerprint(self) -> str:
        return self.config.fingerprint

    @property
    def cache_namespace(self) -> str:
        return self.config.cache_namespace

    @property
    def is_local(self) -> bool:
        return self.config.is_local

    @property
    def provider_kind(self) -> str | None:
        """Canonical provider kind for provider-specific hooks (e.g. ``'dropbox'``, ``'gdrive'``)."""
        return None

    def web_link_label(self) -> str:
        """Display label for opening the current folder in this backend's web UI."""
        return f"Go to {self.label}"

    def web_folder_url(
        self,
        rel_path: str,
        *,
        listing_cache: Any = None,
        folder_cache: Any = None,
    ) -> str | None:
        """Return the provider web UI URL for ``rel_path``, or ``None`` if unsupported."""
        return None


class LocalBackendAdapter(BaseBackendAdapter):
    """Generic local filesystem adapter bound to one validated root directory."""

    def __init__(self, config: BackendConfig, root_path: Path) -> None:
        super().__init__(config)
        self.root_path = root_path.resolve()

    def join_canonical(self, rel_path: str) -> Path:
        """Map one canonical path safely under ``root_path`` using ``safe_join_local``."""
        return safe_join_local(self.root_path, rel_path)


class RcloneBackendAdapter(BaseBackendAdapter):
    """Generic rclone backend adapter bound to one validated remote root."""

    def __init__(self, config: BackendConfig, rclone: Any = None) -> None:
        super().__init__(config)
        self.rclone = rclone

    @property
    def provider_kind(self) -> str | None:
        encoding = (self.capabilities.encoding or "").strip().casefold()
        if encoding == "dropbox":
            return "dropbox"
        if encoding == "drive":
            return "gdrive"
        bid = self.backend_id.casefold()
        prefix = self.root.split(":", 1)[0].casefold() if ":" in self.root else ""
        if bid == "dropbox" or prefix == "dropbox":
            return "dropbox"
        if bid in {"gdrive", "drive"} or prefix in {"gdrive", "drive"}:
            return "gdrive"
        return None

    def web_folder_url(
        self,
        rel_path: str,
        *,
        listing_cache: Any = None,
        folder_cache: Any = None,
    ) -> str | None:
        resolver = _RCLONE_WEB_URL_RESOLVERS.get(self.provider_kind or "")
        if resolver is None:
            return None
        return resolver(self, rel_path, listing_cache, folder_cache)

    def target(self, rel_path: str) -> str:
        """Map one canonical path to an exact rclone target via ``remote_target``."""
        if rel_path:
            # Validate canonical path grammar before mapping.
            logical_segments(rel_path)
        return remote_target(self.config.root, rel_path)


def _dropbox_web_folder_url(
    adapter: RcloneBackendAdapter,
    rel_path: str,
    listing_cache: Any,
    folder_cache: Any,
) -> str:
    del adapter, listing_cache, folder_cache
    segments = logical_segments(rel_path) if rel_path else []
    encoded = "/".join(quote(segment, safe="") for segment in segments)
    return "https://www.dropbox.com/home" + (f"/{encoded}" if encoded else "")


def _lookup_cached_rclone_dir_id(
    adapter: RcloneBackendAdapter,
    rel_path: str,
    *,
    listing_cache: Any = None,
    folder_cache: Any = None,
) -> str | None:
    """Resolve a provider directory ID (e.g. Google Drive folder ID) from cached parent lsjson items."""
    segments = logical_segments(rel_path) if rel_path else []
    if not segments:
        return None
    parent_rel = parent_canonical_path(rel_path)
    leaf = segments[-1]
    raw_items: list[dict[str, Any]] | None = None

    if listing_cache is not None:
        try:
            cached = listing_cache.get(adapter.target(parent_rel), namespace=adapter.cache_namespace)
            if isinstance(cached, list):
                raw_items = [item for item in cached if isinstance(item, dict)]
        except Exception:
            raw_items = None

    if raw_items is None and folder_cache is not None:
        get_for_backend = getattr(folder_cache, "get_for_backend", None)
        if callable(get_for_backend):
            try:
                rec = get_for_backend(adapter.backend_id, parent_rel)
                direct_items = rec.get("direct_items") if isinstance(rec, dict) else None
                if isinstance(direct_items, list):
                    raw_items = [item for item in direct_items if isinstance(item, dict)]
            except Exception:
                raw_items = None

    if raw_items is None and listing_cache is not None:
        get_last_good = getattr(listing_cache, "get_last_good", None)
        if callable(get_last_good):
            try:
                last_good = get_last_good(adapter.target(parent_rel), namespace=adapter.cache_namespace)
                if isinstance(last_good, tuple) and last_good and isinstance(last_good[0], list):
                    raw_items = [item for item in last_good[0] if isinstance(item, dict)]
            except Exception:
                raw_items = None

    if not raw_items:
        return None

    exact_matches = [
        item for item in raw_items
        if bool(item.get("IsDir")) and str(item.get("Name") or "") == leaf and str(item.get("ID") or "").strip()
    ]
    if len(exact_matches) == 1:
        return str(exact_matches[0]["ID"]).strip()
    if len(exact_matches) > 1:
        return None

    leaf_key = filename_compare_key(leaf)
    norm_matches = [
        item for item in raw_items
        if bool(item.get("IsDir"))
        and filename_compare_key(str(item.get("Name") or "")) == leaf_key
        and str(item.get("ID") or "").strip()
    ]
    if len(norm_matches) == 1:
        return str(norm_matches[0]["ID"]).strip()
    return None


def _gdrive_web_folder_url(
    adapter: RcloneBackendAdapter,
    rel_path: str,
    listing_cache: Any,
    folder_cache: Any,
) -> str:
    folder_id = (
        _lookup_cached_rclone_dir_id(
            adapter,
            rel_path,
            listing_cache=listing_cache,
            folder_cache=folder_cache,
        )
        if rel_path
        else None
    )
    if folder_id:
        return f"https://drive.google.com/drive/folders/{quote(folder_id, safe='')}"
    return "https://drive.google.com/drive/my-drive"


_RCLONE_WEB_URL_RESOLVERS: dict[str, Callable[[RcloneBackendAdapter, str, Any, Any], str]] = {
    "dropbox": _dropbox_web_folder_url,
    "gdrive": _gdrive_web_folder_url,
}


class BackendRegistry:
    """Immutable registry of validated backend instances."""

    def __init__(
        self,
        adapters: tuple[BaseBackendAdapter, ...],
        *,
        default_backend_id: str,
        local_backend_id: str | None = None,
        playlist_sync_backend_id: str | None = None,
    ) -> None:
        if not adapters:
            raise BackendConfigError("At least one backend must be configured.")
        by_id: dict[str, BaseBackendAdapter] = {}
        for adapter in adapters:
            if adapter.backend_id in by_id:
                raise BackendConfigError(f"Duplicate backend ID: {adapter.backend_id!r}.")
            by_id[adapter.backend_id] = adapter
        if default_backend_id not in by_id:
            raise BackendConfigError(f"DefaultBackend {default_backend_id!r} is not in Backends.")
        if local_backend_id is not None:
            local_adapter = by_id.get(local_backend_id)
            if local_adapter is None or not isinstance(local_adapter, LocalBackendAdapter):
                raise BackendConfigError(f"Local backend {local_backend_id!r} is not a valid local adapter.")
        if playlist_sync_backend_id is not None and playlist_sync_backend_id not in by_id:
            raise BackendConfigError(
                f"PlaylistSyncBackend {playlist_sync_backend_id!r} is not in Backends."
            )
        self._adapters = adapters
        self._by_id: Mapping[str, BaseBackendAdapter] = by_id
        self.default_backend_id = default_backend_id
        self.local_backend_id = local_backend_id
        self.playlist_sync_backend_id = playlist_sync_backend_id or default_backend_id

    @property
    def backends(self) -> tuple[BaseBackendAdapter, ...]:
        return self._adapters

    @property
    def backend_ids(self) -> tuple[str, ...]:
        return tuple(adapter.backend_id for adapter in self._adapters)

    @property
    def default_backend(self) -> BaseBackendAdapter:
        return self._by_id[self.default_backend_id]

    @property
    def local_backend(self) -> LocalBackendAdapter | None:
        if self.local_backend_id is None:
            return None
        adapter = self._by_id.get(self.local_backend_id)
        return adapter if isinstance(adapter, LocalBackendAdapter) else None

    def has(self, backend_id: str) -> bool:
        return backend_id in self._by_id

    def get(self, backend_id: str) -> BaseBackendAdapter:
        validated = validate_backend_id(backend_id)
        adapter = self._by_id.get(validated)
        if adapter is None:
            raise UnknownBackendError(validated)
        return adapter

    def is_legacy_browse_topology(self) -> bool:
        """Return True only for single-cloud Dropbox or the legacy {dropbox, local} pair."""
        if self.default_backend.is_local or self.default_backend_id != "dropbox":
            return False
        if len(self._adapters) == 1:
            return True
        if len(self._adapters) == 2 and self.local_backend is not None:
            return True
        return False

    def public_metadata(self) -> dict[str, Any]:
        """Return safe public registry metadata for frontend/API responses (no secrets or paths)."""
        return {
            "default_backend": self.default_backend_id,
            "local_backend": self.local_backend_id,
            "playlist_sync_backend": self.playlist_sync_backend_id,
            "backends": [
                adapter.config.to_public_dict(is_default=(adapter.backend_id == self.default_backend_id))
                for adapter in self._adapters
            ],
        }


def build_legacy_backend_registry(
    *,
    remote: str = "dropbox:",
    local_root: Path | None = None,
    rclone: Any = None,
) -> BackendRegistry:
    """Build the backward-compatible default Dropbox + optional local registry."""
    raw_remote = (remote or "dropbox:").strip()
    if ":" not in raw_remote and _RCLONE_REMOTE_NAME_RE.match(raw_remote):
        raw_remote = f"{raw_remote}:"
    normalized_remote = validate_rclone_root(raw_remote)
    adapters: list[BaseBackendAdapter] = []
    local_id: str | None = None
    if local_root is not None:
        resolved_local = local_root.resolve()
        local_caps = _default_capabilities_for("local", "local", str(resolved_local))
        local_cfg = BackendConfig(
            backend_id="local",
            backend_type="local",
            label="Local",
            short_label="L",
            root=str(resolved_local),
            capabilities=local_caps,
            fingerprint=_backend_fingerprint(
                "local",
                "local",
                str(resolved_local),
                local_caps.encoding,
                skip_native_docs=local_caps.skip_native_docs,
                skip_shortcuts=local_caps.skip_shortcuts,
            ),
        )
        adapters.append(LocalBackendAdapter(local_cfg, resolved_local))
        local_id = "local"

    dropbox_caps = _default_capabilities_for("dropbox", "rclone", normalized_remote)
    dropbox_cfg = BackendConfig(
        backend_id="dropbox",
        backend_type="rclone",
        label="Dropbox",
        short_label="D",
        root=normalized_remote,
        capabilities=dropbox_caps,
        fingerprint=_backend_fingerprint(
            "dropbox",
            "rclone",
            normalized_remote,
            dropbox_caps.encoding,
            skip_native_docs=dropbox_caps.skip_native_docs,
            skip_shortcuts=dropbox_caps.skip_shortcuts,
        ),
    )
    adapters.append(RcloneBackendAdapter(dropbox_cfg, rclone=rclone))
    return BackendRegistry(
        tuple(adapters),
        default_backend_id="dropbox",
        local_backend_id=local_id,
        playlist_sync_backend_id="dropbox",
    )


def build_backend_registry_from_config(
    app_config: Mapping[str, Any],
    *,
    cli_remote: str | None = None,
    cli_remote_explicit: bool = False,
    cli_local_root: Path | None = None,
    cli_local_root_explicit: bool = False,
    base_dir: Path | None = None,
    rclone: Any = None,
) -> BackendRegistry:
    """Validate and construct ``BackendRegistry`` from layered app config + CLI overrides."""
    raw_backends = app_config.get("Backends")
    if not raw_backends:
        remote_value = cli_remote or "dropbox:"
        return build_legacy_backend_registry(
            remote=remote_value,
            local_root=cli_local_root,
            rclone=rclone,
        )
    if not isinstance(raw_backends, dict):
        raise BackendConfigError("Config key 'Backends' must be an object mapping backend IDs to definitions.")

    adapters: list[BaseBackendAdapter] = []
    seen_casefold: set[str] = set()
    local_backend_id: str | None = None

    for raw_id, raw_def in raw_backends.items():
        backend_id = validate_backend_id(raw_id)
        folded = backend_id.casefold()
        if folded in seen_casefold:
            raise BackendConfigError(f"Duplicate backend ID: {backend_id!r}.")
        seen_casefold.add(folded)
        if not isinstance(raw_def, dict):
            raise BackendConfigError(f"Backend {backend_id!r} definition must be an object.")
        raw_type = str(raw_def.get("Type", raw_def.get("type", "")) or "").strip().lower()
        if raw_type not in {"local", "rclone"}:
            raise BackendConfigError(
                f"Backend {backend_id!r} has unsupported Type {raw_type!r} (expected 'local' or 'rclone')."
            )
        backend_type: BackendType = "local" if raw_type == "local" else "rclone"
        raw_root = raw_def.get("Root", raw_def.get("root"))
        label = str(raw_def.get("Label", raw_def.get("label", "")) or "").strip() or backend_id.capitalize()
        raw_short = str(raw_def.get("ShortLabel", raw_def.get("short_label", "")) or "").strip()
        short_label = raw_short[:4] if raw_short else _default_short_label(backend_id, label)

        if backend_type == "local":
            if local_backend_id is not None:
                raise BackendConfigError(
                    f"Only one local backend is supported (found {local_backend_id!r} and {backend_id!r})."
                )
            resolved_local = (
                cli_local_root.resolve()
                if (cli_local_root_explicit and cli_local_root is not None)
                else validate_local_root(raw_root, base_dir=base_dir)
            )
            base_caps = _default_capabilities_for(backend_id, "local", str(resolved_local))
            caps = _merge_capabilities(base_caps, raw_def.get("Capabilities", raw_def.get("capabilities")))
            cfg = BackendConfig(
                backend_id=backend_id,
                backend_type="local",
                label=label,
                short_label=short_label,
                root=str(resolved_local),
                capabilities=caps,
                fingerprint=_backend_fingerprint(
                    backend_id,
                    "local",
                    str(resolved_local),
                    caps.encoding,
                    skip_native_docs=caps.skip_native_docs,
                    skip_shortcuts=caps.skip_shortcuts,
                ),
            )
            adapters.append(LocalBackendAdapter(cfg, resolved_local))
            local_backend_id = backend_id
        else:
            root_value = raw_root
            if cli_remote_explicit and cli_remote and backend_id == "dropbox":
                root_value = cli_remote
            normalized_root = validate_rclone_root(root_value)
            base_caps = _default_capabilities_for(backend_id, "rclone", normalized_root)
            caps = _merge_capabilities(base_caps, raw_def.get("Capabilities", raw_def.get("capabilities")))
            cfg = BackendConfig(
                backend_id=backend_id,
                backend_type="rclone",
                label=label,
                short_label=short_label,
                root=normalized_root,
                capabilities=caps,
                fingerprint=_backend_fingerprint(
                    backend_id,
                    "rclone",
                    normalized_root,
                    caps.encoding,
                    skip_native_docs=caps.skip_native_docs,
                    skip_shortcuts=caps.skip_shortcuts,
                ),
            )
            adapters.append(RcloneBackendAdapter(cfg, rclone=rclone))

    # If CLI passed --local-root explicitly and config had no local backend, attach one.
    if cli_local_root_explicit and cli_local_root is not None and local_backend_id is None:
        resolved_local = cli_local_root.resolve()
        local_id = "local"
        if local_id in seen_casefold:
            raise BackendConfigError("Cannot attach CLI --local-root: backend ID 'local' is already used by a non-local backend.")
        local_caps = _default_capabilities_for(local_id, "local", str(resolved_local))
        local_cfg = BackendConfig(
            backend_id=local_id,
            backend_type="local",
            label="Local",
            short_label="L",
            root=str(resolved_local),
            capabilities=local_caps,
            fingerprint=_backend_fingerprint(
                local_id,
                "local",
                str(resolved_local),
                local_caps.encoding,
                skip_native_docs=local_caps.skip_native_docs,
                skip_shortcuts=local_caps.skip_shortcuts,
            ),
        )
        adapters.insert(0, LocalBackendAdapter(local_cfg, resolved_local))
        local_backend_id = local_id

    raw_default = str(app_config.get("DefaultBackend", "") or "").strip()
    if raw_default:
        default_backend_id = validate_backend_id(raw_default)
    elif any(a.backend_id == "dropbox" for a in adapters):
        default_backend_id = "dropbox"
    else:
        non_local = [a.backend_id for a in adapters if not a.is_local]
        default_backend_id = non_local[0] if non_local else adapters[0].backend_id

    raw_playlist_sync = str(app_config.get("PlaylistSyncBackend", "") or "").strip()
    if raw_playlist_sync:
        playlist_sync_backend_id = validate_backend_id(raw_playlist_sync)
    elif any(a.backend_id == "dropbox" for a in adapters):
        playlist_sync_backend_id = "dropbox"
    else:
        playlist_sync_backend_id = default_backend_id

    return BackendRegistry(
        tuple(adapters),
        default_backend_id=default_backend_id,
        local_backend_id=local_backend_id,
        playlist_sync_backend_id=playlist_sync_backend_id,
    )


_BUILTIN_ENCODING_LABELS = {"default", "native", "dropbox", "drive"}


def rclone_flags_for_adapter(adapter: BaseBackendAdapter) -> tuple[str, ...]:
    """Build rclone CLI flags honoring configured backend capabilities/encoding."""
    if not isinstance(adapter, RcloneBackendAdapter):
        return ()
    caps = adapter.capabilities
    flags: list[str] = []
    if caps.skip_native_docs:
        flags.append("--drive-skip-gdocs")
    if caps.skip_shortcuts:
        flags.append("--drive-skip-shortcuts")
    enc = (caps.encoding or "").strip()
    if enc and enc.casefold() not in _BUILTIN_ENCODING_LABELS:
        remote_prefix = adapter.root.split(":", 1)[0].casefold()
        if adapter.backend_id == "dropbox" or remote_prefix == "dropbox":
            flags.extend(["--dropbox-encoding", enc])
        elif adapter.backend_id in {"gdrive", "drive"} or remote_prefix in {"gdrive", "drive"}:
            flags.extend(["--drive-encoding", enc])
    return tuple(flags)


_STANDARD_HASH_ALGORITHMS = frozenset({"sha256", "sha1", "md5"})


def rclone_lsjson_flags_for_adapter(adapter: BaseBackendAdapter) -> tuple[str, ...]:
    """Build rclone ``lsjson`` flags (capabilities/encoding plus ``--hash`` when standard hashes are supported)."""
    if not isinstance(adapter, RcloneBackendAdapter):
        return ()
    flags = list(rclone_flags_for_adapter(adapter))
    algos = {str(a).strip().lower() for a in adapter.capabilities.hash_algorithms}
    if algos & _STANDARD_HASH_ALGORITHMS and "--hash" not in flags:
        flags.append("--hash")
    return tuple(flags)
