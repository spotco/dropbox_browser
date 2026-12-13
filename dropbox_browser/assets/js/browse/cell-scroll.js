// Reusable horizontal cell scroller for narrow/clipped browse table cells.
//
// Each ordinary cell renders its content inside `.browse-cell-scroll`
// (`overflow-x: auto; overflow-y: hidden`). This module provides:
// - touch/pointer swipe vs tap click suppression so horizontal scrolling never
//   accidentally navigates or triggers Preview/Download/Sync/Status;
// - desktop Shift+wheel and keyboard ArrowLeft/ArrowRight horizontal scroll;
// - scroll-offset preservation on same-row in-place updates and clean reset on
//   virtualized row recycling.

var SCROLL_SUPPRESS_THRESHOLD_PX = 2;
var SCROLL_SUPPRESS_WINDOW_MS = 320;
var KEYBOARD_SCROLL_STEP_PX = 48;

function setCellScrollActive(scroller, active) {
  if (!scroller || !scroller.classList) return;
  if (active) {
    if (typeof scroller.classList.add === 'function') scroller.classList.add('is-scroll-active');
  } else if (typeof scroller.classList.remove === 'function') {
    scroller.classList.remove('is-scroll-active');
  }
}

export function captureRowCellScrollOffsets(rowElement) {
  var offsets = {};
  if (!rowElement || typeof rowElement.querySelectorAll !== 'function') return offsets;
  var scrollers = rowElement.querySelectorAll('.browse-cell-scroll[data-cell-scroll]');
  for (var i = 0; i < scrollers.length; i += 1) {
    var scroller = scrollers[i];
    var key = scroller.getAttribute('data-cell-scroll') || '';
    var left = Number(scroller.scrollLeft) || 0;
    if (key && left > 0) offsets[key] = left;
  }
  return offsets;
}

export function restoreRowCellScrollOffsets(rowElement, offsets) {
  if (!rowElement || !offsets || typeof rowElement.querySelectorAll !== 'function') return;
  var keys = Object.keys(offsets);
  if (!keys.length) return;
  var scrollers = rowElement.querySelectorAll('.browse-cell-scroll[data-cell-scroll]');
  for (var i = 0; i < scrollers.length; i += 1) {
    var scroller = scrollers[i];
    var key = scroller.getAttribute('data-cell-scroll') || '';
    if (!key || !Object.prototype.hasOwnProperty.call(offsets, key)) continue;
    var target = Math.max(0, Number(offsets[key]) || 0);
    if (target <= 0) continue;
    var maxScroll = Math.max(0, (Number(scroller.scrollWidth) || 0) - (Number(scroller.clientWidth) || 0));
    var nextLeft = maxScroll > 0 ? Math.min(target, maxScroll) : 0;
    scroller.scrollLeft = nextLeft;
    setCellScrollActive(scroller, nextLeft > 0);
  }
}

export function resetRowCellScrollOffsets(rowElement) {
  if (!rowElement || typeof rowElement.querySelectorAll !== 'function') return;
  var scrollers = rowElement.querySelectorAll('.browse-cell-scroll');
  for (var i = 0; i < scrollers.length; i += 1) {
    if (scrollers[i].scrollLeft) scrollers[i].scrollLeft = 0;
    setCellScrollActive(scrollers[i], false);
  }
}

export function setBrowseCellHtml(cellElement, html) {
  if (!cellElement) return false;
  var host = typeof cellElement.querySelector === 'function'
    ? (cellElement.querySelector('.browse-cell-scroll') || cellElement)
    : cellElement;
  var nextHtml = String(html == null ? '' : html);
  if (host.innerHTML === nextHtml) return false;
  var prevScrollLeft = Number(host.scrollLeft) || 0;
  host.innerHTML = nextHtml;
  if (prevScrollLeft > 0) {
    var maxScroll = Math.max(0, (Number(host.scrollWidth) || 0) - (Number(host.clientWidth) || 0));
    var nextLeft = maxScroll > 0 ? Math.min(prevScrollLeft, maxScroll) : 0;
    host.scrollLeft = nextLeft;
    setCellScrollActive(host, nextLeft > 0);
  }
  return true;
}

function closestCellScroller(target) {
  if (!target || typeof target.closest !== 'function') return null;
  if (target.closest('.ui-popover')) return null;
  return target.closest('.browse-cell-scroll');
}

function isOverflowingHorizontally(scroller) {
  if (!scroller) return false;
  return (Number(scroller.scrollWidth) || 0) > (Number(scroller.clientWidth) || 0) + 1;
}

export function initBrowseCellScroll(options) {
  var root = options && options.root ? options.root : null;
  if (!root || typeof root.addEventListener !== 'function') {
    return { destroy: function () {} };
  }
  if (root.__browseCellScrollApi) return root.__browseCellScrollApi;

  var activeGesture = null;
  var lastScrolledScroller = null;
  var lastScrolledAt = 0;

  function noteGestureStart(target, clientX, clientY, activateScroller) {
    var scroller = closestCellScroller(target);
    lastScrolledScroller = null;
    lastScrolledAt = 0;
    if (!scroller) {
      activeGesture = null;
      return;
    }
    if (activateScroller) setCellScrollActive(scroller, true);
    activeGesture = {
      scroller: scroller,
      startScrollLeft: Number(scroller.scrollLeft) || 0,
      startX: Number(clientX) || 0,
      startY: Number(clientY) || 0,
      scrolled: false,
      vertical: false,
      jsPan: false,
    };
  }

  function onTouchStart(event) {
    var touch = event && event.touches && event.touches.length === 1 ? event.touches[0] : null;
    if (!touch) {
      activeGesture = null;
      return;
    }
    noteGestureStart(event.target, touch.clientX, touch.clientY, true);
  }

  function onTouchMove(event) {
    if (!activeGesture || activeGesture.vertical) return;
    var touch = event && event.touches && event.touches.length === 1 ? event.touches[0] : null;
    if (!touch) return;
    var dx = Math.abs(touch.clientX - activeGesture.startX);
    var dy = Math.abs(touch.clientY - activeGesture.startY);
    if (!activeGesture.scrolled && dy > dx && dy >= 10) {
      activeGesture.vertical = true;
      if (!activeGesture.startScrollLeft) setCellScrollActive(activeGesture.scroller, false);
      return;
    }
    if (activeGesture.jsPan) {
      var targetLeft = Math.max(0, activeGesture.startScrollLeft + (activeGesture.startX - touch.clientX));
      activeGesture.scroller.scrollLeft = targetLeft;
      lastScrolledAt = Date.now();
      return;
    }
    if (activeGesture.scrolled) return;
    if (dx < SCROLL_SUPPRESS_THRESHOLD_PX) return;
    var scrollDelta = Math.abs((Number(activeGesture.scroller.scrollLeft) || 0) - activeGesture.startScrollLeft);
    if (scrollDelta >= SCROLL_SUPPRESS_THRESHOLD_PX) {
      activeGesture.scrolled = true;
      lastScrolledScroller = activeGesture.scroller;
      lastScrolledAt = Date.now();
    } else if (dx >= 10 && dx > dy && isOverflowingHorizontally(activeGesture.scroller)) {
      activeGesture.scrolled = true;
      activeGesture.jsPan = true;
      lastScrolledScroller = activeGesture.scroller;
      lastScrolledAt = Date.now();
      activeGesture.scroller.scrollLeft = Math.max(0, activeGesture.startScrollLeft + (activeGesture.startX - touch.clientX));
    }
  }

  function onTouchEnd() {
    if (!activeGesture) return;
    var scroller = activeGesture.scroller;
    if (activeGesture.vertical) {
      if (!activeGesture.startScrollLeft) setCellScrollActive(scroller, false);
      return;
    }
    var currentLeft = Number(scroller.scrollLeft) || 0;
    if (!activeGesture.scrolled) {
      var scrollDelta = Math.abs(currentLeft - activeGesture.startScrollLeft);
      if (scrollDelta >= SCROLL_SUPPRESS_THRESHOLD_PX) {
        activeGesture.scrolled = true;
        lastScrolledScroller = scroller;
        lastScrolledAt = Date.now();
      }
    }
    if (currentLeft <= 0) setCellScrollActive(scroller, false);
  }

  function onPointerDown(event) {
    if (!event || event.pointerType === 'touch') return;
    noteGestureStart(event.target, event.clientX, event.clientY, false);
  }

  function onScrollCapture(event) {
    var target = event && event.target;
    if (!target || !target.classList || !target.classList.contains('browse-cell-scroll')) return;
    var currentLeft = Number(target.scrollLeft) || 0;
    setCellScrollActive(target, currentLeft > 0 || !!(activeGesture && activeGesture.scroller === target && !activeGesture.vertical));
    if (activeGesture && activeGesture.scroller === target) {
      var delta = Math.abs(currentLeft - activeGesture.startScrollLeft);
      if (delta >= SCROLL_SUPPRESS_THRESHOLD_PX) {
        activeGesture.scrolled = true;
      }
    }
    lastScrolledScroller = target;
    lastScrolledAt = Date.now();
  }

  function onClickCapture(event) {
    var scroller = closestCellScroller(event && event.target);
    if (!scroller) return;
    var now = Date.now();
    var hadActiveGesture = !!(activeGesture && activeGesture.scroller === scroller);
    var suppressFromGesture = !!(hadActiveGesture && activeGesture.scrolled);
    var suppressFromRecentScroll = !hadActiveGesture && !!(
      lastScrolledScroller === scroller && (now - lastScrolledAt) <= SCROLL_SUPPRESS_WINDOW_MS
    );
    activeGesture = null;
    if (suppressFromGesture || suppressFromRecentScroll) {
      lastScrolledScroller = null;
      lastScrolledAt = 0;
      event.preventDefault();
      event.stopPropagation();
    }
  }

  function onWheel(event) {
    if (!event || !event.shiftKey) return;
    var scroller = closestCellScroller(event.target);
    if (!scroller || !isOverflowingHorizontally(scroller)) return;
    var delta = Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
    if (!delta) return;
    var before = scroller.scrollLeft;
    scroller.scrollLeft += delta;
    if (scroller.scrollLeft !== before) {
      setCellScrollActive(scroller, scroller.scrollLeft > 0);
      event.preventDefault();
    }
  }

  function onKeyDown(event) {
    if (!event || (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft')) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    var target = event.target;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT')) return;
    var scroller = closestCellScroller(target);
    if (!scroller || !isOverflowingHorizontally(scroller)) return;
    var step = event.key === 'ArrowRight' ? KEYBOARD_SCROLL_STEP_PX : -KEYBOARD_SCROLL_STEP_PX;
    var before = scroller.scrollLeft;
    scroller.scrollLeft += step;
    if (scroller.scrollLeft !== before) {
      setCellScrollActive(scroller, scroller.scrollLeft > 0);
      event.preventDefault();
    }
  }

  root.addEventListener('touchstart', onTouchStart, { passive: true });
  root.addEventListener('touchmove', onTouchMove, { passive: true });
  root.addEventListener('touchend', onTouchEnd, { passive: true });
  root.addEventListener('touchcancel', onTouchEnd, { passive: true });
  root.addEventListener('pointerdown', onPointerDown, { passive: true });
  root.addEventListener('scroll', onScrollCapture, { capture: true, passive: true });
  root.addEventListener('click', onClickCapture, true);
  root.addEventListener('wheel', onWheel, { passive: false });
  root.addEventListener('keydown', onKeyDown, false);

  var api = {
    destroy: function () {
      root.removeEventListener('touchstart', onTouchStart);
      root.removeEventListener('touchmove', onTouchMove);
      root.removeEventListener('touchend', onTouchEnd);
      root.removeEventListener('touchcancel', onTouchEnd);
      root.removeEventListener('pointerdown', onPointerDown);
      root.removeEventListener('scroll', onScrollCapture, true);
      root.removeEventListener('click', onClickCapture, true);
      root.removeEventListener('wheel', onWheel);
      root.removeEventListener('keydown', onKeyDown);
      delete root.__browseCellScrollApi;
    },
  };
  root.__browseCellScrollApi = api;
  return api;
}
