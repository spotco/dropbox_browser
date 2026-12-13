from __future__ import annotations

import hashlib
import html
import json
import os
from functools import lru_cache
from pathlib import Path
from string import Template
from typing import Any
from urllib.parse import quote, urlencode

from .formatting import display_date, file_type, human_size, status_class
from .paths import canonical_basename, canonical_path, child_canonical_path, logical_segments, parent_canonical_path, remote_target
from .services import diff_label


ICON_BASE_URL = "/assets/icons/material-icon-theme/"
PHOTO_MAP_VENDOR_BASE_URL = "/assets/vendor/leaflet/"
# Keep this list deliberately explicit.  The photo-map client may load these
# vendored files, but the asset handler must not expose licenses, source trees,
# or arbitrary files placed beside the runtime distribution.
PHOTO_MAP_VENDOR_ASSETS = {
    "vendor/leaflet/leaflet.css": "text/css; charset=utf-8",
    "vendor/leaflet/leaflet.js": "application/javascript; charset=utf-8",
    "vendor/leaflet/images/layers.png": "image/png",
    "vendor/leaflet/images/layers-2x.png": "image/png",
    "vendor/leaflet/images/marker-icon.png": "image/png",
    "vendor/leaflet/images/marker-icon-2x.png": "image/png",
    "vendor/leaflet/images/marker-shadow.png": "image/png",
    "vendor/leaflet/markercluster/MarkerCluster.css": "text/css; charset=utf-8",
    "vendor/leaflet/markercluster/MarkerCluster.Default.css": "text/css; charset=utf-8",
    "vendor/leaflet/markercluster/leaflet.markercluster.js": "application/javascript; charset=utf-8",
}
ASSET_DIR = Path(__file__).resolve().parent / "assets"
TEMPLATE_DIR = ASSET_DIR / "templates"


@lru_cache(maxsize=1)
def asset_version_token() -> str:
    """Stable short digest of all CSS/JS assets on disk for cache-busting URLs."""
    h = hashlib.blake2b(digest_size=6)
    candidates: list[Path] = []
    app_css = ASSET_DIR / "app.css"
    if app_css.is_file():
        candidates.append(app_css)
    for sub in ("css", "js"):
        root = ASSET_DIR / sub
        if root.is_dir():
            for p in root.rglob("*"):
                if p.is_file() and p.suffix in {".css", ".js"}:
                    candidates.append(p)
    for path in sorted(candidates, key=lambda item: item.relative_to(ASSET_DIR).as_posix()):
        rel = path.relative_to(ASSET_DIR).as_posix()
        try:
            st = path.stat()
            h.update(f"{rel}\x00{st.st_mtime_ns}\x00{st.st_size}\n".encode("utf-8"))
        except OSError:
            h.update(f"{rel}\x00missing\n".encode("utf-8"))
    return h.hexdigest()


def versioned_asset_base_url() -> str:
    """Return the versioned ``/assets/v/<token>/`` prefix so CSS, JS, and ES submodule imports bust cleanly."""
    return f"/assets/v/{asset_version_token()}/"
FOLDER_ICON = "folder-base.svg"
DEFAULT_FILE_ICON = "document.svg"
FILE_ICON_BY_EXTENSION = {
    ".7z": "zip.svg",
    ".aac": "audio.svg",
    ".avi": "video.svg",
    ".avif": "image.svg",
    ".bash": "console.svg",
    ".bat": "console.svg",
    ".bmp": "image.svg",
    ".bz2": "zip.svg",
    ".cjs": "javascript.svg",
    ".cmd": "console.svg",
    ".com": "exe.svg",
    ".conf": "editorconfig.svg",
    ".cfg": "editorconfig.svg",
    ".csv": "table.svg",
    ".css": "css.svg",
    ".db": "database.svg",
    ".dll": "dll.svg",
    ".doc": "word.svg",
    ".docx": "word.svg",
    ".eot": "font.svg",
    ".env": "editorconfig.svg",
    ".exe": "exe.svg",
    ".fish": "console.svg",
    ".flac": "audio.svg",
    ".gif": "image.svg",
    ".gz": "zip.svg",
    ".heic": "image.svg",
    ".htm": "html.svg",
    ".html": "html.svg",
    ".ico": "image.svg",
    ".ini": "editorconfig.svg",
    ".jpeg": "image.svg",
    ".jpg": "image.svg",
    ".js": "javascript.svg",
    ".json": "json.svg",
    ".jsonl": "json.svg",
    ".lock": "lock.svg",
    ".log": "log.svg",
    ".m4a": "audio.svg",
    ".m4b": "audio.svg",
    ".m4v": "video.svg",
    ".markdown": "markdown.svg",
    ".md": "markdown.svg",
    ".mid": "audio.svg",
    ".midi": "audio.svg",
    ".mjs": "javascript.svg",
    ".mkv": "video.svg",
    ".mov": "video.svg",
    ".mp3": "audio.svg",
    ".mp4": "video.svg",
    ".mpeg": "video.svg",
    ".mpg": "video.svg",
    ".msi": "installation.svg",
    ".nfo": "document.svg",
    ".odp": "powerpoint.svg",
    ".ods": "table.svg",
    ".odt": "word.svg",
    ".ogg": "audio.svg",
    ".oga": "audio.svg",
    ".opus": "audio.svg",
    ".otf": "font.svg",
    ".pdf": "pdf.svg",
    ".png": "image.svg",
    ".ppt": "powerpoint.svg",
    ".pptx": "powerpoint.svg",
    ".ps1": "powershell.svg",
    ".psd1": "powershell.svg",
    ".psm1": "powershell.svg",
    ".py": "python.svg",
    ".pyw": "python.svg",
    ".rar": "zip.svg",
    ".rtf": "document.svg",
    ".sh": "console.svg",
    ".sql": "database.svg",
    ".sqlite": "database.svg",
    ".sqlite3": "database.svg",
    ".svg": "image.svg",
    ".tar": "zip.svg",
    ".text": "document.svg",
    ".tgz": "zip.svg",
    ".tif": "image.svg",
    ".tiff": "image.svg",
    ".toml": "editorconfig.svg",
    ".tsv": "table.svg",
    ".ttf": "font.svg",
    ".txt": "document.svg",
    ".wav": "audio.svg",
    ".webm": "video.svg",
    ".webp": "image.svg",
    ".wma": "audio.svg",
    ".wmv": "video.svg",
    ".woff": "font.svg",
    ".woff2": "font.svg",
    ".xls": "table.svg",
    ".xlsx": "table.svg",
    ".xml": "xml.svg",
    ".xz": "zip.svg",
    ".yaml": "editorconfig.svg",
    ".yml": "editorconfig.svg",
    ".zip": "zip.svg",
    ".zsh": "console.svg",
}


@lru_cache(maxsize=None)
def _template(name: str) -> Template:
    return Template((TEMPLATE_DIR / name).read_text(encoding="utf-8"))


def _render_template(name: str, **values: str) -> str:
    return _template(name).substitute(values)


def _render_static_template(name: str) -> str:
    return _template(name).template


def icon_for_entry(name: str, is_dir: bool) -> str:
    if is_dir:
        return FOLDER_ICON
    base = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    idx = base.rfind(".")
    if idx <= 0 or idx == len(base) - 1 or base[:idx].lstrip(".") == "":
        return DEFAULT_FILE_ICON
    return FILE_ICON_BY_EXTENSION.get(base[idx:].casefold(), DEFAULT_FILE_ICON)


def entry_name_link(href: str, name: str, is_dir: bool) -> str:
    icon_name = icon_for_entry(name, is_dir)
    icon_src = ICON_BASE_URL + quote(icon_name, safe="")
    escaped_name = html.escape(name)
    return (
        f'<a class="name" href="{html.escape(href, quote=True)}" title="{escaped_name}">'
        f'<span class="file-icon-slot">'
        f'<img class="file-icon" src="{icon_src}" alt="" aria-hidden="true" loading="lazy">'
        f'</span>'
        f'<span class="entry-name">{escaped_name}</span>'
        '</a>'
    )


def folder_page_title(
    remote: str,
    rel_path: str,
    *,
    backend_label: str | None = None,
    backend_root: str | None = None,
) -> str:
    root_label = backend_label or "Dropbox"
    folder_name = canonical_basename(rel_path) or root_label
    if backend_root is not None:
        target = remote_target(backend_root, rel_path) if ":" in backend_root else f"{backend_root}:{rel_path}"
    else:
        target = remote_target(remote, rel_path)
    return f"SDB: {folder_name} ({target})"


def _local_root_display_parts(local_root: Path) -> tuple[str, str]:
    parent = str(local_root.parent)
    name = local_root.name or str(local_root)
    if not parent or parent == ".":
        return "", name
    if parent.endswith(("\\", "/")):
        return parent, name
    return parent + os.sep, name


def parent_folder_href(rel_path: str) -> str | None:
    if not rel_path:
        return None
    parent = parent_canonical_path(rel_path)
    if not parent:
        return "/"
    return "/?" + urlencode({"path": parent, "path_schema": 2})


def header_meta_html(app: Any, rel_path: str) -> str:
    if not app.local_root:
        return f'{html.escape(app.remote)} / {breadcrumbs(rel_path)}'
    prefix, root_name = _local_root_display_parts(app.local_root)
    prefix_text = f"{prefix} " if prefix else ""
    links = [f'{html.escape(prefix_text)}<a href="/">{html.escape(root_name)}</a>']
    segments = logical_segments(rel_path) if rel_path else []
    for index, part in enumerate(segments, start=1):
        current = canonical_path(segments[:index])
        href = "/?" + urlencode({"path": current, "path_schema": 2})
        links.append(f'<a href="{html.escape(href, quote=True)}">{html.escape(part)}</a>')
    return r" \ ".join(links)


def server_browse_rows_html(
    app: Any,
    rel_path: str,
    entries: list[dict[str, Any]],
    folder_cache_map: dict | None = None,
    current_folder_cache: dict | None = None,
) -> str:
    rows = "\n".join(entry_row(app, rel_path, entry, folder_cache_map or {}, current_folder_cache or {}) for entry in entries)
    return rows or '<tr><td colspan="7" class="empty">This folder is empty.</td></tr>'


def client_browse_rows_html() -> str:
    return '<tr><td colspan="7" class="empty">Loading folder listing...</td></tr>'


_BROWSE_COLGROUP_HTML = (
    "        <colgroup>\n"
    '          <col data-browse-column="name">\n'
    '          <col data-browse-column="type">\n'
    '          <col data-browse-column="status">\n'
    '          <col data-browse-column="size">\n'
    '          <col data-browse-column="date">\n'
    '          <col data-browse-column="view">\n'
    '          <col data-browse-column="sync">\n'
    "        </colgroup>\n"
)


def browse_head_html() -> str:
    """Column header row shown inside the fixed top bar.

    It is a separate table with the same colgroup as the browse table so it
    stays visible while <main> scrolls. columns.js writes widths to both tables
    and table-head.js keeps it aligned with the body table's left edge, width
    and horizontal scroll offset. Contains $sort_* placeholders.
    """
    return (
        '<div class="browse-head-clip" data-browse-head-clip>\n'
        '      <table class="browse-head-table" data-browse-head-table>\n'
        + _BROWSE_COLGROUP_HTML
        + "        <thead>\n"
        "          <tr>\n"
        '            <th data-browse-column-key="name"><div class="browse-header-cell">$sort_name<button type="button" class="browse-column-resizer" data-browse-column-resizer="name" aria-label="Resize Name column" title="Drag to resize Name column"></button></div></th>\n'
        '            <th data-browse-column-key="type"><div class="browse-header-cell">$sort_type<button type="button" class="browse-column-resizer" data-browse-column-resizer="type" aria-label="Resize Type column" title="Drag to resize Type column"></button></div></th>\n'
        '            <th data-browse-column-key="status"><div class="browse-header-cell">$sort_status<button type="button" class="browse-column-resizer" data-browse-column-resizer="status" aria-label="Resize Status column" title="Drag to resize Status column"></button></div></th>\n'
        '            <th data-browse-column-key="size"><div class="browse-header-cell">$sort_size<button type="button" class="browse-column-resizer" data-browse-column-resizer="size" aria-label="Resize Size column" title="Drag to resize Size column"></button></div></th>\n'
        '            <th data-browse-column-key="date"><div class="browse-header-cell">$sort_date<button type="button" class="browse-column-resizer" data-browse-column-resizer="date" aria-label="Resize Date column" title="Drag to resize Date column"></button></div></th>\n'
        '            <th data-browse-column-key="view"><div class="browse-header-cell"><span>View</span><button type="button" class="browse-column-resizer" data-browse-column-resizer="view" aria-label="Resize View column" title="Drag to resize View column"></button></div></th>\n'
        '            <th data-browse-column-key="sync"><div class="browse-header-cell"><span>Sync</span></div></th>\n'
        "          </tr>\n"
        "        </thead>\n"
        "      </table>\n"
        "    </div>"
    )


def browse_table_html(*, rows_html: str, tbody_attrs: str = "") -> str:
    # The column headers live in the top bar (browse_head_html); this table
    # only carries the colgroup that defines the shared column widths.
    return (
        '<div class="browse-table-shell">\n'
        '      <table class="browse-table" data-browse-table>\n'
        + _BROWSE_COLGROUP_HTML
        + f"        <tbody{tbody_attrs}>{rows_html}</tbody>\n"
        "      </table>\n"
        "    </div>"
    )


def browse_script_tags(client_render: bool) -> str:
    base = versioned_asset_base_url()
    tags = [
        # Playlist sync reads its file path from the opening URL. Capture it
        # before browse modules replace the history entry.
        '<script>window.__dropboxBrowserInitialSearch=window.location.search;</script>',
        f'<script src="{base}js/settings.js"></script>',
        f'<script src="{base}js/popover.js"></script>',
        f'<script src="{base}js/client-log.js"></script>',
        f'<script src="{base}js/bottom-pane.js"></script>',
        f'<script src="{base}js/log.js"></script>',
        f'<script type="module" src="{base}js/browse/main.js"></script>' if client_render else '',
        f'<script type="module" src="{base}js/file-search.js"></script>',
        f'<script type="module" src="{base}js/music.js"></script>',
        f'<script type="module" src="{base}js/video.js"></script>',
        f'<script type="module" src="{base}js/photo-map.js"></script>',
        f'<script type="module" src="{base}js/photo-map-preview.js"></script>',
        f'<script src="{base}js/refresh.js"></script>',
        f'<script src="{base}js/sync.js"></script>',
    ]
    if not client_render:
        tags.append(f'<script type="module" src="{base}js/folder.js"></script>')
    return "\n  ".join(tag for tag in tags if tag)


def client_browse_filter_html() -> str:
    return (
        '<div id="browse-filter-bar" class="browse-filter-bar hidden" hidden>'
        '<div class="browse-filter-group browse-filter-query">'
        '<label for="browse-filter-query">Filter</label>'
        '<input type="search" id="browse-filter-query" placeholder="Filter current folder">'
        '</div>'
        '<div class="browse-filter-group">'
        '<label for="browse-filter-kind">Kind</label>'
        '<select id="browse-filter-kind">'
        '<option value="all">All</option>'
        '<option value="folder">Folders</option>'
        '<option value="file">Files</option>'
        '</select>'
        '</div>'
        '<div class="browse-filter-group">'
        '<label for="browse-filter-status">Status</label>'
        '<select id="browse-filter-status">'
        '<option value="all">All</option>'
        '<option value="Synced">Synced</option>'
        '<option value="Has Diffs">Has Diffs</option>'
        '<option value="Dropbox Only">Dropbox Only</option>'
        '<option value="Local Only">Local Only</option>'
        '<option value="Loading">Loading</option>'
        '</select>'
        '</div>'
        '<div class="browse-filter-group">'
        '<label for="browse-filter-type">Type</label>'
        '<select id="browse-filter-type">'
        '<option value="all">All</option>'
        '</select>'
        '</div>'
        '<div class="browse-filter-summary">'
        '<span id="browse-filter-count">Showing 0 of 0 items</span>'
        '<button type="button" id="browse-filter-reset" class="browse-filter-reset">Clear</button>'
        '</div>'
        '</div>'
    )


def _subtitle_style_attr(app: Any) -> str:
    font_family = str(
        getattr(app, "video_subtitle_font_family", "Arial, Helvetica, sans-serif")
        or "Arial, Helvetica, sans-serif"
    ).strip()
    font_size_px = int(getattr(app, "video_subtitle_font_size_px", 28) or 28)
    font_weight = "700" if bool(getattr(app, "video_subtitle_bold", True)) else "400"
    return html.escape(
        (
            f"--video-subtitle-font-family: {font_family}; "
            f"--video-subtitle-font-size: {font_size_px}px; "
            f"--video-subtitle-font-weight: {font_weight};"
        ),
        quote=True,
    )


def _public_backends_for_page(app: Any) -> dict[str, Any]:
    getter = getattr(app, "public_backend_metadata", None)
    if callable(getter):
        data = getter()
        if isinstance(data, dict):
            return data
    backends: list[dict[str, Any]] = []
    if getattr(app, "local_root", None):
        backends.append({
            "id": "local",
            "display_name": "Local",
            "short_label": "L",
            "kind": "local",
            "is_local": True,
            "readable": True,
            "writable": True,
            "is_default": False,
        })
    backends.append({
        "id": "dropbox",
        "display_name": "Dropbox",
        "short_label": "D",
        "kind": "dropbox",
        "is_local": False,
        "readable": True,
        "writable": True,
        "is_default": True,
    })
    return {
        "default_backend": "dropbox",
        "local_backend": "local" if getattr(app, "local_root", None) else None,
        "playlist_sync_backend": "dropbox",
        "backends": backends,
    }


def _backend_display_label(item: dict[str, Any]) -> str:
    return str(item.get("label") or item.get("display_name") or item.get("id") or "")


def _backend_is_readable(item: dict[str, Any]) -> bool:
    caps = item.get("capabilities")
    if isinstance(caps, dict) and "readable" in caps:
        return bool(caps["readable"])
    return bool(item.get("readable", True))


def _backend_is_writable(item: dict[str, Any]) -> bool:
    caps = item.get("capabilities")
    if isinstance(caps, dict) and "writable" in caps:
        return bool(caps["writable"])
    return bool(item.get("writable", False))


def _render_backend_controls_html(
    public_backends: dict[str, Any],
    active_backend_id: str,
    *,
    client_render: bool,
    active_only: bool = False,
) -> str:
    if not client_render:
        return ""
    backends = public_backends.get("backends") or []
    if len(backends) <= 1:
        return ""
    default_id = str(public_backends.get("default_backend") or "dropbox")
    local_id = public_backends.get("local_backend")
    if (
        len(backends) == 2
        and default_id == "dropbox"
        and local_id == "local"
        and active_backend_id == default_id
        and not active_only
    ):
        return ""
    options: list[str] = []
    for item in backends:
        bid = str(item.get("id") or "")
        label = _backend_display_label(item)
        short_label = str(item.get("short_label") or "")
        readable = _backend_is_readable(item)
        suffix = "" if readable else " (Not readable)"
        display = f"{label} [{short_label}]{suffix}" if short_label else f"{label}{suffix}"
        selected = " selected" if bid == active_backend_id else ""
        disabled = " disabled" if not readable else ""
        options.append(
            f'<option value="{html.escape(bid, quote=True)}"{selected}{disabled}>'
            f'{html.escape(display)}</option>'
        )
    checked_attr = " checked" if active_only else ""
    return (
        '<div class="browse-backend-controls" role="group" aria-label="Active backend selection">'
        '<label class="browse-backend-picker" title="Select active read backend">'
        '<span class="browse-backend-picker-label" aria-hidden="true">Backend</span>'
        '<select id="browse-backend-select" class="browse-backend-select" aria-label="Active backend">'
        + "".join(options)
        + "</select>"
        "</label>"
        '<label class="browse-active-only-toggle" title="Show only items confirmed present on the active backend (excludes local fallback and inactive-only items)">'
        f'<input type="checkbox" id="browse-active-only" aria-label="Active backend only"{checked_attr}>'
        '<span class="browse-active-only-text" aria-hidden="true">Active only</span>'
        "</label>"
        "</div>"
    )


def _render_sync_toggles_html(app: Any, public_backends: dict[str, Any]) -> str:
    backends = public_backends.get("backends") or []
    local_id = public_backends.get("local_backend")
    writable = [item for item in backends if _backend_is_writable(item)]
    if not writable:
        return ""

    def gate_label_html(item: dict[str, Any]) -> str:
        bid = str(item.get("id") or "")
        display = _backend_display_label(item)
        is_local = bool(item.get("is_local", False)) or bid == local_id
        input_id = (
            "enable-to-local"
            if is_local
            else ("enable-write-dropbox" if bid == "dropbox" else f"enable-write-backend-{bid}")
        )
        extra_class = (
            " sync-toggle-local"
            if is_local
            else (" sync-toggle-dropbox" if bid == "dropbox" else " sync-toggle-remote")
        )
        text = "To local" if is_local else f"To {display}"
        title = "Enable sync to local" if is_local else f"Enable sync to {display}"
        return (
            f'<label class="sync-toggle{extra_class}" title="{html.escape(title, quote=True)}">'
            f'<input type="checkbox" id="{html.escape(input_id, quote=True)}" '
            f'data-write-gate-backend="{html.escape(bid, quote=True)}" '
            f'aria-label="{html.escape(title, quote=True)}">'
            f'<span class="sync-toggle-text" aria-hidden="true">{html.escape(text)}</span>'
            "</label>"
        )

    parts = [
        '<div class="sync-toggles" role="group" aria-label="Allow Sync">',
        '<div class="sync-gates-overflow" data-sync-gates-overflow>',
        '<button type="button" id="sync-gates-overflow-toggle" class="sync-gates-overflow-toggle" '
        'aria-expanded="false" aria-controls="sync-gates-overflow-menu" '
        'title="Allow sync destinations">Allow Sync &#9662;</button>',
        '<div id="sync-gates-overflow-menu" class="ui-popover sync-gates-overflow-menu hidden" role="group" '
        'aria-label="Allow sync destinations" hidden>'
        + "".join(gate_label_html(item) for item in writable)
        + "</div></div>",
        "</div>",
    ]
    return "".join(parts)


def _render_generalized_batch_sync_html(public_backends: dict[str, Any], active_backend_id: str) -> str:
    backends = public_backends.get("backends") or []
    readable = [item for item in backends if _backend_is_readable(item)]
    writable = [item for item in backends if _backend_is_writable(item)]
    if len(backends) < 2 or not readable or not writable:
        return ""
    source_options = "".join(
        f'<option value="{html.escape(str(item.get("id") or ""), quote=True)}"'
        f'{" selected" if str(item.get("id") or "") == active_backend_id else ""}>'
        f'{html.escape(_backend_display_label(item))}</option>'
        for item in readable
    )
    dest_checks = "".join(
        f'<label class="gen-batch-dest-option" data-gen-dest-row="{html.escape(str(item.get("id") or ""), quote=True)}">'
        f'<input type="checkbox" class="gen-batch-dest-checkbox" value="{html.escape(str(item.get("id") or ""), quote=True)}"> '
        f'<span>{html.escape(_backend_display_label(item))}</span></label>'
        for item in writable
    )
    return (
        '<div class="gen-batch-sync" data-gen-batch-sync>'
        '<button type="button" id="gen-batch-sync-toggle" class="gen-batch-sync-toggle" '
        'aria-expanded="false" aria-controls="gen-batch-sync-menu">Sync Folder &#9662;</button>'
        '<div id="gen-batch-sync-menu" class="ui-popover gen-batch-sync-menu hidden" role="dialog" '
        'aria-label="Sync current folder" hidden>'
        '<label class="gen-batch-field">Source '
        f'<select id="gen-batch-source">{source_options}</select></label>'
        '<fieldset class="gen-batch-dests"><legend>Destinations</legend>'
        f'{dest_checks}'
        '<div class="gen-batch-dests-empty hidden" data-gen-dests-empty hidden>'
        'Enable sync to a destination in the top bar.</div></fieldset>'
        '<label class="gen-batch-recursive"><input type="checkbox" id="batch-recursive"> Recursive</label>'
        '<div class="gen-batch-actions">'
        '<button type="button" id="gen-batch-sync-plan-btn" class="batch-sync-gen">Plan Folder Sync</button>'
        '</div></div></div>'
    )


def _open_local_folder_label() -> str:
    import sys

    if sys.platform == "win32":
        return "Open in Explorer"
    if sys.platform == "darwin":
        return "Reveal in Finder"
    return "Open Local Folder"


def backend_folder_links_for_page(
    app: Any,
    rel_path: str,
    current_local_folder: str = "",
) -> list[dict[str, str]]:
    """Build dropdown action entries for every configured backend on the current folder."""
    links: list[dict[str, str]] = []
    registry = getattr(app, "backend_registry", None)
    listing_cache = getattr(app, "listing_cache", None)
    folder_cache = getattr(app, "folder_cache", None)
    backends = list(getattr(registry, "backends", ())) if registry is not None else []

    local_added = False
    for adapter in backends:
        if getattr(adapter, "is_local", False):
            if getattr(app, "local_root", None) and current_local_folder:
                links.append(
                    {
                        "kind": "copy_local",
                        "backend_id": adapter.backend_id,
                        "label": "Copy Folder Path",
                        "path": current_local_folder,
                    }
                )
                links.append(
                    {
                        "kind": "open_local",
                        "backend_id": adapter.backend_id,
                        "label": _open_local_folder_label(),
                        "rel_path": rel_path,
                        "path": current_local_folder,
                    }
                )
                local_added = True
            continue
        if callable(getattr(adapter, "web_folder_url", None)):
            url = adapter.web_folder_url(rel_path, listing_cache=listing_cache, folder_cache=folder_cache)
            if url:
                # If Google Drive's folder ID isn't cached yet for a non-root path, route via
                # /open-remote so clicking resolves the exact folder ID live and redirects there.
                if (
                    rel_path
                    and getattr(adapter, "provider_kind", None) == "gdrive"
                    and url == "https://drive.google.com/drive/my-drive"
                ):
                    url = "/open-remote?" + urlencode(
                        {"backend": adapter.backend_id, "path": rel_path, "path_schema": "2"}
                    )
                label_fn = getattr(adapter, "web_link_label", None)
                label = label_fn() if callable(label_fn) else f"Go to {getattr(adapter, 'label', None) or adapter.backend_id}"
                links.append(
                    {
                        "kind": "remote_web",
                        "backend_id": adapter.backend_id,
                        "label": label,
                        "url": url,
                    }
                )

    if not local_added and getattr(app, "local_root", None) and current_local_folder:
        links.insert(
            0,
            {
                "kind": "open_local",
                "backend_id": "local",
                "label": _open_local_folder_label(),
                "rel_path": rel_path,
                "path": current_local_folder,
            },
        )
        links.insert(
            0,
            {
                "kind": "copy_local",
                "backend_id": "local",
                "label": "Copy Folder Path",
                "path": current_local_folder,
            },
        )
    return links


def _render_folder_open_dropdown_html(links: list[dict[str, str]]) -> str:
    items_html: list[str] = []
    for entry in links:
        kind = entry.get("kind") or ""
        backend_id = entry.get("backend_id") or ""
        label = entry.get("label") or ""
        if kind == "copy_local":
            path_val = entry.get("path") or ""
            items_html.append(
                f'<button type="button" class="folder-open-item copy-path" role="menuitem" '
                f'data-backend-id="{html.escape(backend_id, quote=True)}" '
                f'data-copy-path="{html.escape(path_val, quote=True)}">{html.escape(label)}</button>'
            )
        elif kind == "open_local":
            rel_val = entry.get("rel_path") or ""
            path_val = entry.get("path") or ""
            items_html.append(
                f'<button type="button" class="folder-open-item open-local-explorer" role="menuitem" '
                f'data-backend-id="{html.escape(backend_id, quote=True)}" '
                f'data-open-local-rel="{html.escape(rel_val, quote=True)}" '
                f'title="{html.escape(path_val, quote=True)}">{html.escape(label)}</button>'
            )
        elif kind == "remote_web":
            url_val = entry.get("url") or ""
            extra_cls = " dropbox-link" if backend_id == "dropbox" else ""
            items_html.append(
                f'<a class="folder-open-item{extra_cls}" role="menuitem" '
                f'data-backend-id="{html.escape(backend_id, quote=True)}" '
                f'href="{html.escape(url_val, quote=True)}" '
                f'target="_blank" rel="noopener noreferrer">{html.escape(label)}</a>'
            )
    hidden_attr = "" if items_html else " hidden"
    return (
        f'<div class="folder-open-menu-wrap" data-folder-open-menu{hidden_attr}>'
        '<button type="button" id="folder-open-toggle" class="folder-open-toggle" '
        'aria-expanded="false" aria-controls="folder-open-menu">Open &#9662;</button>'
        '<div id="folder-open-menu" class="ui-popover folder-open-menu hidden" role="menu" '
        'aria-label="Open or copy folder location" hidden>'
        f'{"".join(items_html)}'
        '</div></div>'
    )


def page_html(
    app: Any,
    rel_path: str,
    entries: list[dict[str, Any]],
    sort_key: str,
    direction: str,
    msg: str,
    folder_cache_map: dict | None = None,
    current_folder_cache: dict | None = None,
    *,
    active_backend_id: str | None = None,
    active_only: bool = False,
) -> str:
    client_render = bool(getattr(app, "client_render", False))
    public_backends = _public_backends_for_page(app)
    default_backend_id = str(public_backends.get("default_backend") or "dropbox")
    local_backend_id = str(public_backends.get("local_backend") or "")
    effective_backend_id = str(active_backend_id or default_backend_id)
    if client_render:
        rows_html = client_browse_rows_html()
        tbody_attrs = ' id="browse-rows"'
    else:
        rows_html = server_browse_rows_html(app, rel_path, entries, folder_cache_map, current_folder_cache)
        tbody_attrs = ""
    browse_filter_html = client_browse_filter_html() if client_render else ""
    crumbs = breadcrumbs(rel_path)
    registry = getattr(app, "backend_registry", None)
    title_adapter = None
    if registry is not None:
        try:
            title_adapter = registry.get(effective_backend_id)
        except Exception:
            title_adapter = None
    if title_adapter is not None:
        page_title = folder_page_title(
            app.remote,
            rel_path,
            backend_label=title_adapter.label or effective_backend_id,
            backend_root=(title_adapter.backend_id if title_adapter.is_local else title_adapter.root),
        )
    else:
        page_title = folder_page_title(app.remote, rel_path)
    refresh_params: dict[str, Any] = {"path": rel_path, "refresh": "1", "path_schema": 2}
    if effective_backend_id != default_backend_id:
        refresh_params["backend"] = effective_backend_id
    refresh_href = "/?" + urlencode(refresh_params)
    local_note = (
        f"Comparing with {html.escape(str(app.local_root))}"
        if app.local_root
        else "Local comparison disabled"
    )
    header_meta = header_meta_html(app, rel_path)
    up_level_href = parent_folder_href(rel_path) or "/"
    up_level_state = "" if parent_folder_href(rel_path) else ' aria-disabled="true" tabindex="-1"'
    msg_html = f'<p class="notice">{html.escape(msg)}</p>' if msg else ""
    current_local_folder = ""
    if app.local_root:
        try:
            display_path = app.local_display_path(rel_path, backend_id=effective_backend_id, cache_only=True)
        except TypeError:
            display_path = app.local_display_path(rel_path)
        current_local_folder = str(display_path) if display_path is not None else ""
    backend_controls = _render_backend_controls_html(
        public_backends,
        effective_backend_id,
        client_render=client_render,
        active_only=active_only,
    )
    sync_toggles = _render_sync_toggles_html(app, public_backends)
    gen_batch_html = _render_generalized_batch_sync_html(public_backends, effective_backend_id)
    backend_folder_links = backend_folder_links_for_page(app, rel_path, current_local_folder)
    folder_open_html = _render_folder_open_dropdown_html(backend_folder_links)
    has_legacy_pair = bool(app.local_root) and default_backend_id == "dropbox"
    if has_legacy_pair:
        topbar_actions = (
            '<div class="topbar-actions">'
            '<button type="button" id="browse-filter-toggle" class="browse-filter-toggle">Show Filters</button>'
            '<button type="button" id="browse-column-reset" class="browse-column-reset">Reset Columns</button>'
            f'{folder_open_html}'
            '<button type="button" class="batch-sync batch-to-dropbox" data-batch-action="local_to_dropbox_all">Sync All Local to Dropbox</button>'
            '<button type="button" class="batch-sync batch-to-local batch-delete-command" data-batch-action="download_local_only_delete_bat">DL .bat file to delete all local-only files</button>'
            '<button type="button" class="batch-sync batch-to-local" data-batch-action="dropbox_only_to_local_all">Copy all Dropbox-Only Files to Local</button>'
            f'{gen_batch_html}'
            '</div>'
        )
    elif gen_batch_html or client_render:
        topbar_actions = (
            '<div class="topbar-actions">'
            '<button type="button" id="browse-filter-toggle" class="browse-filter-toggle">Show Filters</button>'
            '<button type="button" id="browse-column-reset" class="browse-column-reset">Reset Columns</button>'
            f'{folder_open_html}'
            f'{gen_batch_html}'
            '</div>'
        )
    else:
        topbar_actions = ""
    music_library_poll_delay_ms = int(getattr(app, "music_library_poll_delay_ms", 4000) or 4000)
    client_log_subsystems = getattr(app, "client_log_subsystems", {}) or {}

    def sort_link(label: str, key: str) -> str:
        href = "/?" + urlencode({"path": rel_path, "path_schema": 2})
        indicator = " ^" if sort_key == key and direction == "asc" else " v" if sort_key == key else ""
        return (
            f'<a data-browse-sort="{key}" data-browse-sort-label="{html.escape(label, quote=True)}" '
            f'href="{html.escape(href, quote=True)}">{label}{indicator}</a>'
        )

    table_html = browse_table_html(rows_html=rows_html, tbody_attrs=tbody_attrs)
    head_html = Template(browse_head_html()).substitute(
        sort_name=sort_link("Name", "name"),
        sort_type=sort_link("Type", "type"),
        sort_status=sort_link("Status", "status"),
        sort_size=sort_link("Size", "size"),
        sort_date=sort_link("Date", "date"),
    )

    return _render_template(
        "page.html",
        asset_base_url=versioned_asset_base_url(),
        icon_base_url=ICON_BASE_URL,
        page_title=html.escape(page_title),
        header_meta_html=header_meta,
        up_level_href=html.escape(up_level_href, quote=True),
        up_level_state=up_level_state,
        backend_controls=backend_controls,
        sync_toggles=sync_toggles,
        crumbs=crumbs,
        refresh_href=html.escape(refresh_href, quote=True),
        topbar_actions=topbar_actions,
        msg_html=msg_html,
        browse_filter_html=browse_filter_html,
        browse_head_html=head_html,
        browse_table_html=table_html,
        file_search_html=_render_static_template("file_search.html"),
        music_player_html=_render_template(
            "music_player.html",
            music_waveform_cache_entry_limit_attr=html.escape(
                str(getattr(app, "music_waveform_cache_entry_limit", 20)), quote=True
            ),
            music_waveform_max_resolution_attr=html.escape(
                str(getattr(app, "music_waveform_max_resolution", 256)), quote=True
            ),
        ),
        video_player_html=_render_static_template("video_player.html"),
        photo_map_html=_render_static_template("photo_map.html"),
        current_folder_attr=html.escape(rel_path, quote=True),
        current_sort_key_attr=html.escape(sort_key, quote=True),
        current_sort_direction_attr=html.escape(direction, quote=True),
        active_backend_attr=html.escape(effective_backend_id, quote=True),
        default_backend_attr=html.escape(default_backend_id, quote=True),
        local_backend_attr=html.escape(local_backend_id, quote=True),
        backends_json_attr=html.escape(json.dumps(public_backends, separators=(",", ":")), quote=True),
        music_library_poll_delay_ms_attr=html.escape(str(music_library_poll_delay_ms), quote=True),
        subtitle_style_attr=_subtitle_style_attr(app),
        client_render_attr="1" if client_render else "0",
        client_log_enabled_attr="1" if bool(getattr(app, "client_log_enabled", True)) else "0",
        client_log_subsystems_attr=html.escape(json.dumps(client_log_subsystems, sort_keys=True), quote=True),
        browse_script_tags=browse_script_tags(client_render),
    )


def preview_html(
    *,
    rel_path: str,
    source: str,
    media_kind: str = "video",
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
) -> str:
    title = canonical_basename(rel_path) or "Media Preview"
    query = urlencode({"path": rel_path, "source": source, "path_schema": 2})
    poster_query = urlencode({"path": rel_path, "source": source, "path_schema": 2})
    poster_endpoint = "/thumbnail?" if media_kind == "photo" else "/video/endpoints/thumbnail?"
    if backend_id or pinned_backend_id:
        query_params: dict[str, Any] = {"path": rel_path, "path_schema": 2}
        if backend_id:
            query_params["backend"] = backend_id
        if pinned_backend_id:
            query_params["pinned_backend"] = pinned_backend_id
            query_params["strict"] = "1"
        if pinned_version:
            query_params["pinned_version"] = pinned_version
        query = urlencode(query_params)
        poster_query = query
    return _render_template(
        "preview.html",
        asset_base_url=versioned_asset_base_url(),
        title=html.escape(title),
        path_attr=html.escape(rel_path, quote=True),
        source_attr=html.escape(source, quote=True),
        kind_attr=html.escape(media_kind, quote=True),
        backend_attr=html.escape(backend_id or "", quote=True),
        pinned_backend_attr=html.escape(pinned_backend_id or "", quote=True),
        pinned_version_attr=html.escape(pinned_version or "", quote=True),
        download_href=html.escape("/download?" + query, quote=True),
        poster_href=html.escape(poster_endpoint + poster_query, quote=True),
    )


def breadcrumbs(rel_path: str) -> str:
    links = ['<a href="/">Dropbox</a>']
    segments = logical_segments(rel_path) if rel_path else []
    for index, part in enumerate(segments, start=1):
        current = canonical_path(segments[:index])
        href = "/?" + urlencode({"path": current, "path_schema": 2})
        links.append(f'<a href="{html.escape(href, quote=True)}">{html.escape(part)}</a>')
    return " / ".join(links)


def dropbox_home_url(rel_path: str) -> str:
    segments = logical_segments(rel_path) if rel_path else []
    encoded = "/".join(quote(segment, safe="") for segment in segments)
    return "https://www.dropbox.com/home" + (f"/{encoded}" if encoded else "")


def remote_web_link_for_backend(app: Any, adapter: Any, rel_path: str) -> tuple[str | None, str | None]:
    """Delegate provider web-UI URL resolution to the active backend adapter."""
    listing_cache = getattr(app, "listing_cache", None)
    folder_cache = getattr(app, "folder_cache", None)
    if adapter is not None and callable(getattr(adapter, "web_folder_url", None)):
        url = adapter.web_folder_url(rel_path, listing_cache=listing_cache, folder_cache=folder_cache)
        if url:
            label_fn = getattr(adapter, "web_link_label", None)
            label = label_fn() if callable(label_fn) else f"Go to {getattr(adapter, 'label', None) or 'Remote'}"
            return url, label
    if adapter is not None and getattr(adapter, "is_local", False):
        registry = getattr(app, "backend_registry", None)
        if registry is not None:
            default_id = getattr(registry, "default_backend_id", None)
            ordered = list(getattr(registry, "backends", ()))
            if default_id:
                ordered.sort(key=lambda b: 0 if b.backend_id == default_id else 1)
            for candidate in ordered:
                if getattr(candidate, "is_local", False):
                    continue
                if callable(getattr(candidate, "web_folder_url", None)):
                    url = candidate.web_folder_url(rel_path, listing_cache=listing_cache, folder_cache=folder_cache)
                    if url:
                        return url, candidate.web_link_label()
    return None, None


def _sync_buttons(rel_path: str, kind: str, status: str) -> str:
    directions: list[tuple[str, str]] = []
    if status == "Local Only":
        directions.append(("local_to_dropbox", "Copy Local -> Dropbox"))
    elif status == "Dropbox Only":
        directions.append(("dropbox_to_local", "Copy Dropbox -> Local"))
    elif status == "Has Diffs":
        directions.append(("local_to_dropbox", "Copy Local -> Dropbox"))
        directions.append(("dropbox_to_local", "Copy Dropbox -> Local"))
    forms = []
    for direction, label in directions:
        forms.append(
            f'<form class="sync-form" data-sync-direction="{html.escape(direction)}" action="/sync" method="post">'
            f'<input type="hidden" name="path" value="{html.escape(rel_path)}">'
            '<input type="hidden" name="path_schema" value="2">'
            f'<input type="hidden" name="kind" value="{html.escape(kind)}">'
            f'<input type="hidden" name="direction" value="{html.escape(direction)}">'
            '<input type="hidden" name="enable_to_local" value="0">'
            '<input type="hidden" name="enable_write_dropbox" value="0">'
            f'<button type="submit">{html.escape(label)}</button>'
            '</form>'
        )
    return "".join(forms)


def _sync_cell(rel_path: str, kind: str, status: str, enabled: bool) -> str:
    attrs = f' data-sync-path="{html.escape(rel_path)}" data-sync-kind="{html.escape(kind)}"'
    buttons = _sync_buttons(rel_path, kind, status) if enabled and kind == "file" else ""
    return f'<td class="sync"{attrs}>{buttons}</td>'


def _copy_path_button(app: Any, row: dict[str, Any], child_path: str, is_dir: bool) -> str:
    if not app.local_root:
        return ""
    stored_local = row.get("local_path")
    if stored_local:
        local_path = Path(stored_local)
    else:
        display_path = app.local_display_path(child_path)
        if display_path is None:
            return ""
        local_path = display_path
    copy_path = local_path
    label = "Copy Folder Path" if is_dir else "Copy Filepath"
    return (
        f'<button type="button" class="copy-path" data-copy-path="{html.escape(str(copy_path))}">'
        f'{label}'
        '</button>'
    )


def entry_row(app: Any, rel_path: str, row: dict[str, Any], folder_cache_map: dict | None = None, current_folder_cache: dict | None = None) -> str:
    name = row["name"]
    child_path = child_canonical_path(rel_path, name)
    status = row.get("status_label") or ("Both" if row["remote"] and row["local"] else "Dropbox Only" if row["remote"] else "Local Only")
    is_dir = row["is_dir"]
    sort_date_value = (
        row.get("cached_mtime")
        if is_dir and row.get("cached_mtime") is not None
        else max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
    ) or 0
    common_row_attrs = (
        f' data-row-kind="{"folder" if is_dir else "file"}"'
        f' data-sort-name="{html.escape(name.casefold())}"'
        f' data-sort-date="{sort_date_value}"'
    )
    type_text = file_type(name, is_dir)
    status_attrs = ""
    sync_enabled = bool(app.local_root)

    if is_dir:
        if row["remote"]:
            cached = (folder_cache_map or {}).get(name)
            if app.local_root and not row.get("ambiguous"):
                if not row["local"]:
                    status = "Dropbox Only"
                elif cached is not None and cached.get("diff_complete"):
                    status = diff_label(cached.get("diff_status"))
                else:
                    status = "Loading"
            if cached is not None:
                complete = cached.get("complete", False)
                sz = human_size(cached["size"]) if cached.get("size") is not None else "—"
                ct = f' ({cached["file_count"]:,} files)' if cached.get("file_count") is not None else ""
                spinner = '' if complete else '<span class="spinner"></span> '
                size_td = f'<td class="col-size">{spinner}{html.escape(sz + ct)}</td>'
                date_td = f'<td class="col-date">{spinner}{display_date(cached.get("newest_mtime"))}</td>'
            else:
                pending_cell = '<span class="folder-pending"><span class="spinner"></span> calculating\u2026</span>'
                size_td = f'<td class="col-size">{pending_cell}</td>'
                date_td = f'<td class="col-date">{pending_cell}</td>'
            row_attrs = common_row_attrs + f' data-folder-path="{html.escape(child_path)}"'
        else:
            if app.local_root:
                status = "Local Only"
            size_td = '<td class="col-size">—</td>'
            date_td = f'<td class="col-date">{display_date(row.get("local_mtime"))}</td>'
            row_attrs = common_row_attrs
        name_html = entry_name_link("/?" + urlencode({"path": child_path, "path_schema": 2}), name, True)
        copy_button = _copy_path_button(app, row, child_path, True) if row["local"] else ""
        view_td = f'<td class="view-actions">{copy_button}</td>'
        sync_td = _sync_cell(child_path, "folder", status, sync_enabled)
    else:
        source = "remote" if row["remote"] else "local"
        if app.local_root and not row.get("ambiguous"):
            if not row["remote"]:
                status = "Local Only"
            elif not row["local"]:
                status = "Dropbox Only"
            else:
                file_status = ((current_folder_cache or {}).get("file_statuses") or {}).get(name, {})
                status = diff_label(file_status.get("diff_status"))
                status_attrs = f' data-file-status-path="{html.escape(child_path)}"'
        size = row.get("remote_size") if row.get("remote_size") is not None else row.get("local_size")
        date_value = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0) or None
        size_td = f'<td class="col-size">{human_size(size or 0)}</td>'
        date_td = f'<td class="col-date">{display_date(date_value)}</td>'
        row_attrs = common_row_attrs + status_attrs
        query = urlencode({"path": child_path, "source": source, "path_schema": 2})
        name_html = entry_name_link("/file?" + query, name, False)
        copy_button = _copy_path_button(app, row, child_path, False) if row["local"] else ""
        escaped_query = html.escape(query, quote=True)
        view_td = f'<td class="view-actions"><a href="/file?{escaped_query}">Preview</a> <a href="/download?{escaped_query}">Download</a>{copy_button}</td>'
        sync_td = _sync_cell(child_path, "file", status, sync_enabled)

    return f"""<tr{row_attrs}>
  <td class="col-name">{name_html}</td>
  <td>{html.escape(type_text)}</td>
  <td><span class="status {status_class(status)}">{status}</span></td>
  {size_td}
  {date_td}
  {view_td}
  {sync_td}
</tr>"""


def error_html(status: Any, message: str) -> str:
    return _render_template(
        "error.html",
        asset_base_url=versioned_asset_base_url(),
        status_value=html.escape(str(status.value)),
        status_phrase=html.escape(status.phrase),
        message=html.escape(message),
    )
