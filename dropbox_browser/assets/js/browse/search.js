import {filenameCompareKey} from '../filename-compare-key.js';

function normalizeFilterText(value) {
  return filenameCompareKey(String(value == null ? '' : value).trim());
}

export function normalizeBrowseFilters(filters) {
  var normalized = filters || {};
  return {
    query: String(normalized.query || ''),
    kind: normalized.kind === 'file' || normalized.kind === 'folder' ? normalized.kind : 'all',
    status: normalized.status && normalized.status !== 'all' ? String(normalized.status) : 'all',
    type: normalized.type && normalized.type !== 'all' ? String(normalized.type) : 'all',
  };
}

export function hasActiveBrowseFilters(filters) {
  var normalized = normalizeBrowseFilters(filters);
  return !!(normalized.query || normalized.kind !== 'all' || normalized.status !== 'all' || normalized.type !== 'all');
}

export function isConfirmedActivePresent(row, activeBackend) {
  if (!row || typeof row !== 'object') return false;
  if (row.replicas && typeof row.replicas === 'object' && activeBackend) {
    var replica = row.replicas[activeBackend];
    return !!(replica && replica.state === 'present');
  }
  return !!row.remote;
}

export function rowMatchesBrowseFilters(row, filters, options) {
  var normalized = normalizeBrowseFilters(filters);
  if (options && options.activeOnly && !isConfirmedActivePresent(row, options.activeBackend || '')) {
    return false;
  }
  if (normalized.kind !== 'all' && row.kind !== normalized.kind) return false;
  if (normalized.status !== 'all' && row.status_label !== normalized.status) return false;
  if (normalized.type !== 'all' && row.type_label !== normalized.type) return false;
  if (!normalized.query) return true;
  var haystack = normalizeFilterText(row.display_name || '');
  return haystack.indexOf(normalizeFilterText(normalized.query)) !== -1;
}

export function filterBrowseRows(rows, filters, options) {
  var list = Array.isArray(rows) ? rows : [];
  var normalized = normalizeBrowseFilters(filters);
  return list.filter(function (row) {
    return rowMatchesBrowseFilters(row, normalized, options);
  });
}

export function collectBrowseTypeOptions(rows) {
  var seen = {};
  (Array.isArray(rows) ? rows : []).forEach(function (row) {
    if (!row || !row.type_label) return;
    seen[String(row.type_label)] = true;
  });
  return Object.keys(seen).sort(function (left, right) {
    return left.localeCompare(right);
  });
}
