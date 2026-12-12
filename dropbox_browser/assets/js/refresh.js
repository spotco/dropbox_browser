(function () {
  var link = document.getElementById('refresh-cache');
  var blocker = document.getElementById('refresh-blocker');
  var message = document.getElementById('refresh-message');
  var progress = document.getElementById('refresh-progress-bar');
  var pageState = document.body ? document.body.dataset : {};
  if (!link || !blocker || !message) return;

  var shiftDown = false;
  var refreshing = false;

  function formBody(fields) {
    var params = new URLSearchParams();
    Object.keys(fields).forEach(function (key) { params.set(key, fields[key]); });
    if (Object.prototype.hasOwnProperty.call(fields, 'path')) params.set('path_schema', '2');
    return params;
  }

  function setShiftState(active) {
    shiftDown = !!active;
    link.textContent = shiftDown ? '\u21bb refresh all children' : '\u21bb refresh';
    link.title = shiftDown ? 'Refresh cached metadata for this folder and all known child folders' : 'Refresh cached metadata for this folder';
  }

  function showBlocker(text) {
    message.textContent = text;
    if (progress) {
      progress.className = 'running';
      progress.style.width = '';
      progress.style.background = '';
    }
    blocker.classList.remove('hidden');
  }

  function hideBlocker() {
    blocker.classList.add('hidden');
    if (progress) {
      progress.className = '';
      progress.style.width = '';
      progress.style.background = '';
    }
  }

  function clientBrowseReloadAvailable() {
    var body = document.body;
    var client = window.DropboxBrowseClient;
    return !!(
      body &&
      body.dataset.clientRender === '1' &&
      client &&
      (typeof client.refreshCurrentFolderInPlace === 'function' || typeof client.reloadCurrentFolder === 'function')
    );
  }

  // Re-list the current folder without a page reload. The in-place refresh
  // keeps the rows on screen (and the scroll position) until the new listing
  // arrives; the bottom panel and its media players are never touched.
  function reloadBrowseListing(recursive) {
    var client = window.DropboxBrowseClient;
    var reload = typeof client.refreshCurrentFolderInPlace === 'function'
      ? client.refreshCurrentFolderInPlace({refresh: true})
      : client.reloadCurrentFolder({refresh: true, history: 'replace', scroll: false});
    return Promise.resolve(reload).then(function (loaded) {
      if (!loaded) throw new Error('Could not reload folder listing.');
    });
  }

  document.addEventListener('keydown', function (event) {
    if (event.key === 'Shift') setShiftState(true);
  });
  document.addEventListener('keyup', function (event) {
    if (event.key === 'Shift') setShiftState(false);
  });
  window.addEventListener('blur', function () {
    setShiftState(false);
  });
  link.addEventListener('mousemove', function (event) {
    setShiftState(event.shiftKey);
  });
  link.addEventListener('mouseleave', function () {
    if (!shiftDown) setShiftState(false);
  });
  link.addEventListener('click', function (event) {
    event.preventDefault();
    if (refreshing) return;
    refreshing = true;
    var recursive = !!event.shiftKey;
    showBlocker(recursive ? 'Refreshing current folder and known child folders' : 'Refreshing current folder');
    var activeBackend = (pageState.activeBackend || '').trim();
    if (!activeBackend) {
      try {
        activeBackend = (new URLSearchParams(window.location.search || '').get('backend') || '').trim();
      } catch (_err) {
        activeBackend = '';
      }
    }
    var refreshFields = {
      path: pageState.currentFolderPath || '',
      recursive: recursive ? '1' : '0',
      all_backends: '1'
    };
    if (clientBrowseReloadAvailable()) {
      refreshFields.defer_reload = '1';
    }
    if (activeBackend) {
      refreshFields.backend = activeBackend;
    }
    if (window.__dropboxBrowseClientId) {
      refreshFields.client_id = String(window.__dropboxBrowseClientId);
      if (typeof window.__dropboxBrowseNavSeq === 'number') {
        refreshFields.nav_seq = String(window.__dropboxBrowseNavSeq);
      }
    }
    fetch('/refresh-cache', {
      method: 'POST',
      body: formBody(refreshFields)
    })
      .then(function (r) {
        if (!r.ok) throw new Error('Refresh request failed');
        return r.json();
      })
      .then(function () {
        if (clientBrowseReloadAvailable()) {
          message.textContent = 'Cache invalidated. Reloading folder listing...';
          return reloadBrowseListing(recursive).then(function () {
            refreshing = false;
            hideBlocker();
          });
        }
        // Server-rendered pages have no client listing to update.
        message.textContent = 'Cache invalidated. Reloading page';
        window.location.reload();
        return undefined;
      })
      .catch(function (err) {
        refreshing = false;
        message.textContent = err.message || 'Refresh failed';
        if (progress) {
          progress.className = '';
          progress.style.width = '100%';
          progress.style.background = '#8a1f1f';
        }
      });
  });
  setShiftState(false);
}());
