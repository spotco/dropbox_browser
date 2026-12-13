(function (root, factory) {
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.UIPopover = api;
  }
}(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this), function () {
  var DEFAULT_MARGIN = 8;
  var DEFAULT_GAP = 4;
  var MIN_WIDTH = 160;
  var MIN_HEIGHT = 80;
  var HOST_ID = 'ui-popover-host';

  var activeEntry = null;
  var globalListenersInstalled = false;
  var repositionFrame = 0;
  var portalRecords = typeof WeakMap === 'function' ? new WeakMap() : null;

  function toFinite(value, fallback) {
    var num = Number(value);
    return isFinite(num) ? num : fallback;
  }

  function getVisibleViewport(win) {
    var w = win || (typeof window !== 'undefined' ? window : null);
    if (!w) {
      return { left: 0, top: 0, width: 1280, height: 800 };
    }
    var docEl = w.document && w.document.documentElement;
    var layoutWidth = toFinite(w.innerWidth, docEl ? toFinite(docEl.clientWidth, 1280) : 1280);
    var layoutHeight = toFinite(w.innerHeight, docEl ? toFinite(docEl.clientHeight, 800) : 800);
    var vv = w.visualViewport;
    if (vv && toFinite(vv.width, 0) > 0 && toFinite(vv.height, 0) > 0) {
      return {
        left: toFinite(vv.offsetLeft, 0),
        top: toFinite(vv.offsetTop, 0),
        width: toFinite(vv.width, layoutWidth),
        height: toFinite(vv.height, layoutHeight),
      };
    }
    return {
      left: 0,
      top: 0,
      width: layoutWidth,
      height: layoutHeight,
    };
  }

  function isAnchorVisibleInViewport(anchorRect, viewport) {
    if (!anchorRect || !viewport) return false;
    if (anchorRect.width <= 0 && anchorRect.height <= 0) return false;
    var vvRight = viewport.left + viewport.width;
    var vvBottom = viewport.top + viewport.height;
    return (
      anchorRect.right > viewport.left + 1 &&
      anchorRect.left < vvRight - 1 &&
      anchorRect.bottom > viewport.top + 1 &&
      anchorRect.top < vvBottom - 1
    );
  }

  function computePopoverPosition(anchorRect, panelSize, viewport, options) {
    var opts = options || {};
    var margin = Math.max(0, toFinite(opts.margin, DEFAULT_MARGIN));
    var gap = Math.max(0, toFinite(opts.gap, DEFAULT_GAP));
    var align = opts.align === 'end' ? 'end' : 'start';
    var vvLeft = toFinite(viewport && viewport.left, 0);
    var vvTop = toFinite(viewport && viewport.top, 0);
    var vvWidth = Math.max(MIN_WIDTH, toFinite(viewport && viewport.width, 1280));
    var vvHeight = Math.max(MIN_HEIGHT, toFinite(viewport && viewport.height, 800));
    var vvRight = vvLeft + vvWidth;
    var vvBottom = vvTop + vvHeight;

    var maxWidth = Math.max(MIN_WIDTH, Math.floor(vvWidth - margin * 2));
    var maxTotalHeight = Math.max(MIN_HEIGHT, Math.floor(vvHeight - margin * 2));

    var rawWidth = Math.max(0, toFinite(panelSize && panelSize.width, 200));
    var rawHeight = Math.max(0, toFinite(panelSize && panelSize.height, 120));
    var width = Math.min(rawWidth, maxWidth);

    var preferredLeft = align === 'end'
      ? (toFinite(anchorRect && anchorRect.right, vvLeft + margin) - width)
      : toFinite(anchorRect && anchorRect.left, vvLeft + margin);
    var minLeft = vvLeft + margin;
    var maxLeft = Math.max(minLeft, vvRight - width - margin);
    var left = Math.max(minLeft, Math.min(preferredLeft, maxLeft));

    var anchorTop = toFinite(anchorRect && anchorRect.top, vvTop + margin);
    var anchorBottom = toFinite(anchorRect && anchorRect.bottom, anchorTop);
    var spaceBelow = Math.floor(vvBottom - margin - (anchorBottom + gap));
    var spaceAbove = Math.floor((anchorTop - gap) - (vvTop + margin));

    var placement = 'bottom';
    var availableHeight = spaceBelow;
    if (rawHeight > spaceBelow && spaceAbove > spaceBelow) {
      placement = 'top';
      availableHeight = spaceAbove;
    }

    var maxHeight = Math.min(maxTotalHeight, Math.max(MIN_HEIGHT, availableHeight));
    var effectiveHeight = Math.min(rawHeight, maxHeight);

    var top;
    if (placement === 'top') {
      top = anchorTop - gap - effectiveHeight;
    } else {
      top = anchorBottom + gap;
    }

    var minTop = vvTop + margin;
    var maxTop = Math.max(minTop, vvBottom - effectiveHeight - margin);
    top = Math.max(minTop, Math.min(top, maxTop));

    var boundedHeight = placement === 'top'
      ? Math.max(MIN_HEIGHT, Math.floor(anchorTop - gap - top))
      : Math.max(MIN_HEIGHT, Math.floor(vvBottom - margin - top));

    return {
      left: Math.round(left),
      top: Math.round(top),
      maxWidth: Math.round(maxWidth),
      maxHeight: Math.round(Math.min(maxTotalHeight, boundedHeight)),
      placement: placement,
    };
  }

  function supportsNativePopover(panel) {
    return !!(
      panel &&
      typeof panel.showPopover === 'function' &&
      typeof panel.hidePopover === 'function'
    );
  }

  function ensurePortalHost(doc) {
    if (!doc || !doc.body) return null;
    var host = doc.getElementById(HOST_ID);
    if (!host) {
      host = doc.createElement('div');
      host.id = HOST_ID;
      host.className = 'ui-popover-host';
      doc.body.appendChild(host);
    }
    return host;
  }

  function portalPanelToBody(panel) {
    if (!panel || !panel.ownerDocument || !panel.ownerDocument.body) return false;
    var doc = panel.ownerDocument;
    var host = ensurePortalHost(doc);
    if (!host) return false;
    if (panel.parentNode === host) return true;
    var parent = panel.parentNode;
    var placeholder = null;
    if (parent && parent !== doc.body) {
      placeholder = doc.createComment('ui-popover-anchor');
      parent.insertBefore(placeholder, panel);
    }
    if (portalRecords) {
      portalRecords.set(panel, { parent: parent, placeholder: placeholder });
    } else {
      panel.__uiPopoverPortalRecord = { parent: parent, placeholder: placeholder };
    }
    host.appendChild(panel);
    return true;
  }

  function restorePortaledPanel(panel) {
    if (!panel) return;
    var record = portalRecords ? portalRecords.get(panel) : panel.__uiPopoverPortalRecord;
    if (!record) return;
    if (portalRecords) portalRecords.delete(panel);
    else delete panel.__uiPopoverPortalRecord;
    if (record.placeholder && record.placeholder.parentNode) {
      record.placeholder.parentNode.insertBefore(panel, record.placeholder);
      record.placeholder.parentNode.removeChild(record.placeholder);
    } else if (record.parent && record.parent.isConnected) {
      record.parent.appendChild(panel);
    }
  }

  function cancelScheduledReposition() {
    if (repositionFrame && typeof window !== 'undefined' && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(repositionFrame);
    }
    repositionFrame = 0;
  }

  function isTriggerClippedOutByScrollAncestors(trigger, anchorRect) {
    if (!trigger || !anchorRect) return false;
    var win = trigger.ownerDocument && trigger.ownerDocument.defaultView;
    if (!win || typeof win.getComputedStyle !== 'function') return false;
    var node = trigger.parentElement;
    while (node && node !== trigger.ownerDocument.body && node !== trigger.ownerDocument.documentElement) {
      var cs = win.getComputedStyle(node);
      var clipsX = cs.overflowX === 'hidden' || cs.overflowX === 'auto' || cs.overflowX === 'scroll' || cs.overflowX === 'clip';
      var clipsY = cs.overflowY === 'hidden' || cs.overflowY === 'auto' || cs.overflowY === 'scroll' || cs.overflowY === 'clip';
      if (clipsX || clipsY) {
        var r = node.getBoundingClientRect();
        if (clipsX && (anchorRect.right <= r.left + 1 || anchorRect.left >= r.right - 1)) {
          return true;
        }
        if (clipsY && (anchorRect.bottom <= r.top + 1 || anchorRect.top >= r.bottom - 1)) {
          return true;
        }
      }
      node = node.parentElement;
    }
    return false;
  }

  function positionEntry(entry, closeIfAnchorHidden) {
    if (!entry || !entry.panel || !entry.trigger) return false;
    var panel = entry.panel;
    var trigger = entry.trigger;
    if (!panel.isConnected || !trigger.isConnected) {
      close(panel);
      return false;
    }
    var win = panel.ownerDocument && panel.ownerDocument.defaultView;
    var viewport = getVisibleViewport(win);
    var anchorRect = trigger.getBoundingClientRect();
    if (closeIfAnchorHidden && (!isAnchorVisibleInViewport(anchorRect, viewport) || isTriggerClippedOutByScrollAncestors(trigger, anchorRect))) {
      close(panel);
      return false;
    }

    var margin = Math.max(0, toFinite(entry.margin, DEFAULT_MARGIN));
    var maxAllowedWidth = Math.max(MIN_WIDTH, Math.floor(viewport.width - margin * 2));
    var maxAllowedHeight = Math.max(MIN_HEIGHT, Math.floor(viewport.height - margin * 2));
    // Reset stale left/top before measuring so fixed shrink-to-fit sizing does not
    // artificially wrap against a previous right-edge offset.
    panel.style.left = String(Math.round(viewport.left)) + 'px';
    panel.style.top = String(Math.round(viewport.top)) + 'px';
    panel.style.right = 'auto';
    panel.style.bottom = 'auto';
    panel.style.maxWidth = String(maxAllowedWidth) + 'px';
    panel.style.maxHeight = String(maxAllowedHeight) + 'px';

    var measuredRect = panel.getBoundingClientRect();
    var panelSize = {
      width: measuredRect.width || panel.offsetWidth || 200,
      height: measuredRect.height || panel.offsetHeight || 120,
    };
    var pos = computePopoverPosition(anchorRect, panelSize, viewport, {
      align: entry.align,
      gap: entry.gap,
      margin: margin,
    });
    panel.style.left = String(pos.left) + 'px';
    panel.style.top = String(pos.top) + 'px';
    panel.style.right = 'auto';
    panel.style.bottom = 'auto';
    panel.style.maxWidth = String(pos.maxWidth) + 'px';
    panel.style.maxHeight = String(pos.maxHeight) + 'px';
    panel.setAttribute('data-popover-placement', pos.placement);
    return true;
  }

  function scheduleReposition(closeIfAnchorHidden) {
    if (!activeEntry) return;
    if (repositionFrame) return;
    var win = typeof window !== 'undefined' ? window : null;
    if (win && typeof win.requestAnimationFrame === 'function') {
      repositionFrame = win.requestAnimationFrame(function () {
        repositionFrame = 0;
        if (activeEntry) positionEntry(activeEntry, !!closeIfAnchorHidden);
      });
      return;
    }
    positionEntry(activeEntry, !!closeIfAnchorHidden);
  }

  function onDocumentPointerDown(event) {
    if (!activeEntry) return;
    var target = event && event.target;
    if (!target) return;
    if (activeEntry.panel && activeEntry.panel.contains(target)) return;
    if (activeEntry.trigger && activeEntry.trigger.contains(target)) return;
    close(activeEntry.panel);
  }

  function onDocumentClick(event) {
    if (!activeEntry) return;
    var target = event && event.target;
    if (!target) return;
    if (activeEntry.panel && activeEntry.panel.contains(target)) return;
    if (activeEntry.trigger && activeEntry.trigger.contains(target)) return;
    close(activeEntry.panel);
  }

  function onDocumentKeyDown(event) {
    if (!activeEntry) return;
    if (event && event.key === 'Escape') {
      var triggerToFocus = activeEntry.trigger;
      close(activeEntry.panel, { restoreFocus: true });
      if (triggerToFocus && triggerToFocus.isConnected && typeof triggerToFocus.focus === 'function') {
        try {
          triggerToFocus.focus({ preventScroll: true });
        } catch (_err) {
          triggerToFocus.focus();
        }
      }
    }
  }

  function onDocumentScroll(event) {
    if (!activeEntry) return;
    var target = event && event.target;
    if (target && activeEntry.panel && (target === activeEntry.panel || activeEntry.panel.contains(target))) {
      return;
    }
    scheduleReposition(true);
  }

  function onViewportChange() {
    if (!activeEntry) return;
    scheduleReposition(true);
  }

  function onBrowseContextChange() {
    if (!activeEntry) return;
    closeAll();
  }

  function installGlobalListeners() {
    if (globalListenersInstalled || typeof document === 'undefined' || typeof window === 'undefined') return;
    globalListenersInstalled = true;
    // Listen to pointerdown in addition to click: iOS WebKit does not dispatch
    // document click events when tapping non-interactive background elements.
    document.addEventListener('pointerdown', onDocumentPointerDown, { capture: true, passive: true });
    document.addEventListener('click', onDocumentClick, false);
    document.addEventListener('keydown', onDocumentKeyDown, false);
    document.addEventListener('scroll', onDocumentScroll, { capture: true, passive: true });
    window.addEventListener('resize', onViewportChange, { passive: true });
    window.addEventListener('orientationchange', onViewportChange, { passive: true });
    if (window.visualViewport && typeof window.visualViewport.addEventListener === 'function') {
      window.visualViewport.addEventListener('resize', onViewportChange, { passive: true });
      window.visualViewport.addEventListener('scroll', onViewportChange, { passive: true });
    }
    window.addEventListener('browse-folder-changed', onBrowseContextChange);
    window.addEventListener('browse-backend-changed', onBrowseContextChange);
  }

  function hidePanelVisual(panel, usedNativePopover) {
    if (!panel) return;
    if (usedNativePopover && typeof panel.hidePopover === 'function') {
      try {
        panel.hidePopover();
      } catch (_err) {}
    }
    panel.hidden = true;
    panel.classList.add('hidden');
    panel.classList.remove('ui-popover-open');
    panel.removeAttribute('data-popover-open');
    panel.removeAttribute('data-popover-placement');
    if (panel.style) {
      panel.style.left = '';
      panel.style.top = '';
      panel.style.maxWidth = '';
      panel.style.maxHeight = '';
    }
  }

  function close(panel, options) {
    if (!activeEntry) return false;
    if (panel && activeEntry.panel !== panel) return false;
    var entry = activeEntry;
    activeEntry = null;
    cancelScheduledReposition();

    var doc = entry.panel && entry.panel.ownerDocument;
    var activeEl = doc && doc.activeElement;
    var focusWasInsidePanel = !!(activeEl && entry.panel && typeof entry.panel.contains === 'function' && entry.panel.contains(activeEl));

    hidePanelVisual(entry.panel, entry.usedNativePopover);
    if (entry.portaled && entry.restoreOnClose) {
      restorePortaledPanel(entry.panel);
    }
    if (entry.trigger && typeof entry.trigger.setAttribute === 'function') {
      entry.trigger.setAttribute('aria-expanded', 'false');
    }
    if (typeof entry.onClose === 'function') {
      try {
        entry.onClose(entry.panel, entry.trigger, options || {});
      } catch (_err) {}
    }
    if (
      focusWasInsidePanel &&
      !(options && options.restoreFocus === false) &&
      entry.trigger &&
      entry.trigger.isConnected &&
      typeof entry.trigger.focus === 'function'
    ) {
      try {
        entry.trigger.focus({ preventScroll: true });
      } catch (_err) {
        entry.trigger.focus();
      }
    }
    return true;
  }

  function closeIfInside(container) {
    if (!activeEntry || !container || typeof container.contains !== 'function') return false;
    var triggerInside = !!(activeEntry.trigger && container.contains(activeEntry.trigger));
    var panelInside = !!(activeEntry.panel && container.contains(activeEntry.panel));
    if (triggerInside || panelInside) {
      return close(activeEntry.panel, { restoreFocus: false });
    }
    return false;
  }

  function closeAll() {
    if (!activeEntry) return false;
    return close(activeEntry.panel);
  }

  function isOpen(panel) {
    if (!activeEntry) return false;
    if (!panel) return true;
    return activeEntry.panel === panel;
  }

  function getActive() {
    return activeEntry ? { panel: activeEntry.panel, trigger: activeEntry.trigger } : null;
  }

  function open(options) {
    var opts = options || {};
    var panel = opts.panel;
    var trigger = opts.trigger;
    if (!panel || !trigger) return false;
    installGlobalListeners();

    if (activeEntry && activeEntry.panel !== panel) {
      close(activeEntry.panel);
    } else if (activeEntry && activeEntry.panel === panel) {
      activeEntry.trigger = trigger;
      activeEntry.align = opts.align || activeEntry.align || 'start';
      activeEntry.gap = opts.gap !== undefined ? opts.gap : activeEntry.gap;
      activeEntry.margin = opts.margin !== undefined ? opts.margin : activeEntry.margin;
      positionEntry(activeEntry, false);
      return true;
    }

    var canNative = supportsNativePopover(panel);
    // Portal to a body-level host by default so popovers escape every overflow
    // and stacking ancestor even on browsers without top-layer Popover API.
    // Callers that must keep DOM descendants inside a table row (portal: false)
    // stay in-place when native top-layer showPopover() is supported and fall
    // back to body portaling otherwise.
    var shouldPortal = opts.portal !== undefined ? !!opts.portal : true;
    if (!shouldPortal && !canNative) {
      shouldPortal = true;
    }
    var restoreOnClose = opts.restoreOnClose !== undefined ? !!opts.restoreOnClose : true;
    var portaled = false;
    if (shouldPortal) {
      portaled = portalPanelToBody(panel);
    }

    panel.classList.add('ui-popover');
    panel.hidden = false;
    panel.classList.remove('hidden');
    panel.classList.add('ui-popover-open');
    panel.setAttribute('data-popover-open', '1');

    var usedNativePopover = false;
    if (canNative) {
      if (panel.getAttribute('popover') !== 'manual') {
        panel.setAttribute('popover', 'manual');
      }
      try {
        panel.showPopover();
        usedNativePopover = true;
      } catch (_err) {
        usedNativePopover = false;
      }
    }

    trigger.setAttribute('aria-expanded', 'true');

    activeEntry = {
      panel: panel,
      trigger: trigger,
      align: opts.align || 'start',
      gap: opts.gap !== undefined ? opts.gap : DEFAULT_GAP,
      margin: opts.margin !== undefined ? opts.margin : DEFAULT_MARGIN,
      portaled: portaled,
      restoreOnClose: restoreOnClose,
      usedNativePopover: usedNativePopover,
      onClose: typeof opts.onClose === 'function' ? opts.onClose : null,
    };

    positionEntry(activeEntry, false);
    if (opts.focusPanel && typeof panel.focus === 'function') {
      if (!panel.hasAttribute('tabindex')) panel.setAttribute('tabindex', '-1');
      try {
        panel.focus({ preventScroll: true });
      } catch (_err) {
        panel.focus();
      }
    }
    return true;
  }

  function toggle(options) {
    var opts = options || {};
    var panel = opts.panel;
    var trigger = opts.trigger;
    if (!panel || !trigger) return false;
    if (activeEntry && activeEntry.panel === panel && activeEntry.trigger === trigger) {
      close(panel);
      return false;
    }
    return open(opts);
  }

  function reposition() {
    if (!activeEntry) return false;
    return positionEntry(activeEntry, false);
  }

  return {
    open: open,
    toggle: toggle,
    close: close,
    closeAll: closeAll,
    closeIfInside: closeIfInside,
    isOpen: isOpen,
    getActive: getActive,
    reposition: reposition,
    getVisibleViewport: getVisibleViewport,
    computePopoverPosition: computePopoverPosition,
    isAnchorVisibleInViewport: isAnchorVisibleInViewport,
  };
}));
