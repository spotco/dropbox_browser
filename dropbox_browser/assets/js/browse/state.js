import {normalizeBrowseState, normalizeSortDirection, normalizeSortKey} from './api.js';
import {isConfirmedActivePresent} from './search.js';

export function createBrowseState(initialState) {
  var normalized = normalizeBrowseState(initialState);
  var input = initialState || {};
  return {
    path: normalized.path,
    reveal: normalized.reveal,
    sort: normalized.sort,
    dir: normalized.dir,
    backend: normalized.backend,
    defaultBackend: typeof input.defaultBackend === 'string' ? input.defaultBackend : '',
    localBackend: typeof input.localBackend === 'string' ? input.localBackend : '',
    backends: Array.isArray(input.backends) ? input.backends.slice() : [],
    activeOnly: normalized.activeOnly,
    pendingComparisonBackends: [],
    backendStates: {},
    refresh: normalized.refresh,
    rows: [],
    windowed: false,
    windowTotalCount: 0,
    windowUnfilteredTotalCount: 0,
    windowRevision: '',
    windowPageSize: 200,
    windowTypeOptions: [],
    windowRevealIndex: null,
    pendingMetadataPaths: [],
    pollCurrentFileStatuses: false,
    filters: normalized.filters,
    loading: false,
    error: null,
  };
}

export function reconcileBrowseRows(existingRows, incomingRows, options) {
  var opts = options || {};
  var activeOnly = !!opts.activeOnly;
  var activeBackend = typeof opts.activeBackend === 'string' ? opts.activeBackend : '';
  var byId = {};
  var result = [];
  var incoming = Array.isArray(incomingRows) ? incomingRows : [];
  incoming.forEach(function (row) {
    if (!row) return;
    if (activeOnly && !isConfirmedActivePresent(row, activeBackend)) return;
    var key = row.id || ((row.kind || 'file') + ':' + (row.path || ''));
    if (byId[key]) return;
    byId[key] = row;
    result.push(row);
  });
  return result;
}

export function applyBrowseSnapshot(state, payload) {
  var page = payload && payload.page ? payload.page : {};
  var sort = payload && payload.sort ? payload.sort : {};
  var selection = payload && payload.selection ? payload.selection : {};
  if (typeof selection.active_backend === 'string' && selection.active_backend) {
    state.backend = selection.active_backend;
  } else if (typeof page.backend === 'string' && page.backend) {
    state.backend = page.backend;
  }
  if (typeof selection.default_backend === 'string') {
    state.defaultBackend = selection.default_backend;
  }
  if (typeof selection.local_backend === 'string' || selection.local_backend === null) {
    state.localBackend = selection.local_backend || '';
  }
  if (Array.isArray(selection.backends)) {
    state.backends = selection.backends.slice();
  }
  if (typeof selection.active_only === 'boolean') {
    state.activeOnly = selection.active_only;
  }
  state.backendStates = selection.backend_states && typeof selection.backend_states === 'object'
    ? Object.assign({}, selection.backend_states)
    : {};
  state.pendingComparisonBackends = Array.isArray(selection.pending_comparison_backends)
    ? selection.pending_comparison_backends.slice()
    : (Array.isArray(payload && payload.current_folder_info && payload.current_folder_info.pending_comparison_backends)
      ? payload.current_folder_info.pending_comparison_backends.slice()
      : []);
  state.rows = reconcileBrowseRows(
    state.rows,
    Array.isArray(payload && payload.rows) ? payload.rows : [],
    {activeBackend: state.backend, activeOnly: state.activeOnly},
  );
  if (payload && payload.windowed === true && payload.window && typeof payload.window === 'object') {
    var win = payload.window;
    state.windowed = true;
    state.windowTotalCount = Math.max(0, Number(win.total_count) || 0);
    state.windowUnfilteredTotalCount = Math.max(0, Number(win.unfiltered_total_count) || state.windowTotalCount);
    state.windowRevision = String(win.window_revision || '');
    state.windowPageSize = Math.max(1, Number(win.limit) || 200);
    state.windowTypeOptions = Array.isArray(win.type_options) ? win.type_options.slice() : [];
    state.windowRevealIndex = typeof win.reveal_index === 'number' && isFinite(win.reveal_index)
      ? Math.max(0, Math.floor(win.reveal_index))
      : null;
  } else {
    state.windowed = false;
    state.windowTotalCount = state.rows.length;
    state.windowUnfilteredTotalCount = state.rows.length;
    state.windowRevision = '';
    state.windowPageSize = 200;
    state.windowTypeOptions = [];
    state.windowRevealIndex = null;
  }
  state.pendingMetadataPaths = Array.isArray(payload && payload.pending_metadata_paths)
    ? payload.pending_metadata_paths.slice()
    : [];
  state.path = typeof page.path === 'string' ? page.path : state.path;
  state.sort = sort.current_key ? normalizeSortKey(sort.current_key) : state.sort;
  state.dir = sort.current_direction ? normalizeSortDirection(sort.current_direction) : state.dir;
  state.refresh = false;
  state.pollCurrentFileStatuses = !!(
    (payload && payload.current_folder_info && payload.current_folder_info.poll_current_file_statuses)
    || state.pendingComparisonBackends.length > 0
  );
  state.loading = false;
  state.error = null;
  return state;
}

export function setBrowseLoading(state, loading) {
  state.loading = !!loading;
  if (loading) state.error = null;
  return state;
}

export function setBrowseError(state, message) {
  state.loading = false;
  state.error = message || 'Unknown browse error.';
  return state;
}
