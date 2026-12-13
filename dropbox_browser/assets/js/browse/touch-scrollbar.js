// Mobile/touch fast-scrub scrollbar controller for the virtualized browse table.
// Designed for iOS Safari & Android Chrome where native scrollbars are non-draggable:
// - Uses touchstart/touchmove (non-passive) without double-scrubbing pointer events.
// - Tracks ResizeObserver on <main> and visualViewport so bottom-panel resizes and
//   iOS browser toolbar collapse keep the rail aligned.

export function computeTouchScrollbarGeometry(input) {
  var rectTop = Number(input && input.rectTop) || 0;
  var rectHeight = Number(input && input.rectHeight) || 0;
  var scrollTop = Math.max(0, Number(input && input.scrollTop) || 0);
  var scrollHeight = Math.max(0, Number(input && input.scrollHeight) || 0);
  var clientHeight = Math.max(0, Number(input && input.clientHeight) || 0);
  var viewportHeight = Number(input && input.viewportHeight) || 0;
  var minThumbHeight = Number(input && input.minThumbHeight) || 48;

  var maxScrollTop = Math.max(0, scrollHeight - clientHeight);
  if (maxScrollTop <= 0 || rectHeight <= 0) {
    return {
      visible: false,
      railTop: 0,
      railHeight: 0,
      thumbHeight: minThumbHeight,
      thumbTop: 0,
      maxScrollTop: 0,
      travel: 1,
    };
  }

  var visibleBottom = viewportHeight > 0 ? Math.min(rectTop + rectHeight, viewportHeight) : (rectTop + rectHeight);
  var railTop = Math.max(0, Math.round(rectTop) + 6);
  var availableHeight = Math.max(0, Math.round(visibleBottom - railTop) - 18);
  var railHeight = Math.max(80, availableHeight);
  var thumbRatio = clientHeight / Math.max(1, scrollHeight);
  var thumbHeight = Math.max(
    minThumbHeight,
    Math.min(Math.round(railHeight * 0.45), Math.round(railHeight * thumbRatio)),
  );
  var travel = Math.max(1, railHeight - thumbHeight);
  var ratio = Math.max(0, Math.min(1, scrollTop / maxScrollTop));
  var thumbTop = Math.round(ratio * travel);

  return {
    visible: true,
    railTop: railTop,
    railHeight: railHeight,
    thumbHeight: thumbHeight,
    thumbTop: thumbTop,
    maxScrollTop: maxScrollTop,
    travel: travel,
  };
}

export function scrubRatioForClientY(clientY, metrics) {
  var travel = Math.max(1, (metrics.railHeight || 0) - (metrics.thumbHeight || 48));
  var rawY = clientY - (metrics.railTop || 0) - ((metrics.thumbHeight || 48) / 2);
  return Math.max(0, Math.min(1, rawY / travel));
}

export function createTouchScrollbarController(options) {
  var railEl = options && options.railEl;
  var thumbEl = options && options.thumbEl;
  var scrollEl = options && options.scrollEl;
  var body = options && options.body;
  var isEnabled = options && typeof options.isEnabled === 'function' ? options.isEnabled : function () { return true; };
  var onScrub = options && typeof options.onScrub === 'function' ? options.onScrub : function () {};
  var onDragStart = options && typeof options.onDragStart === 'function' ? options.onDragStart : function () {};
  var onDragEnd = options && typeof options.onDragEnd === 'function' ? options.onDragEnd : function () {};

  var activeMode = null; // null | 'pointer' | 'touch'
  var activePointerId = null;
  var metrics = {
    visible: false,
    railTop: 0,
    railHeight: 0,
    thumbHeight: 48,
    thumbTop: 0,
    maxScrollTop: 0,
    travel: 1,
  };

  function hideRail() {
    if (!railEl) return;
    railEl.classList.add('hidden');
    railEl.setAttribute('aria-hidden', 'true');
    metrics.visible = false;
    metrics.maxScrollTop = 0;
  }

  function sync() {
    if (!railEl || !thumbEl || !scrollEl) return;
    if (!isEnabled()) {
      hideRail();
      return;
    }
    var rect = typeof scrollEl.getBoundingClientRect === 'function'
      ? scrollEl.getBoundingClientRect()
      : {top: 0, height: scrollEl.clientHeight || 0};
    var viewportHeight = (
      typeof window !== 'undefined' && window.visualViewport && typeof window.visualViewport.height === 'number'
        ? window.visualViewport.height + (window.visualViewport.offsetTop || 0)
        : (typeof window !== 'undefined' ? window.innerHeight || 0 : 0)
    );
    metrics = computeTouchScrollbarGeometry({
      rectTop: rect.top,
      rectHeight: rect.height,
      scrollTop: scrollEl.scrollTop,
      scrollHeight: scrollEl.scrollHeight,
      clientHeight: scrollEl.clientHeight,
      viewportHeight: viewportHeight,
    });
    if (!metrics.visible) {
      hideRail();
      return;
    }
    railEl.style.top = metrics.railTop + 'px';
    railEl.style.height = metrics.railHeight + 'px';
    thumbEl.style.height = metrics.thumbHeight + 'px';
    thumbEl.style.transform = 'translate3d(0,' + metrics.thumbTop + 'px,0)';
    if (railEl.classList.contains('hidden')) {
      railEl.classList.remove('hidden');
      railEl.setAttribute('aria-hidden', 'false');
    }
  }

  function scrubToClientY(clientY) {
    if (!scrollEl || !thumbEl || !isEnabled()) return;
    sync();
    if (!metrics.visible || metrics.maxScrollTop <= 0) return;
    var ratio = scrubRatioForClientY(clientY, metrics);
    scrollEl.scrollTop = Math.round(ratio * metrics.maxScrollTop);
    thumbEl.style.transform = 'translate3d(0,' + Math.round(ratio * metrics.travel) + 'px,0)';
    onScrub(ratio);
  }

  function beginDrag(mode, clientY, pointerId) {
    if (activeMode !== null) {
      if (activeMode === mode) scrubToClientY(clientY);
      return;
    }
    activeMode = mode;
    activePointerId = pointerId !== undefined ? pointerId : null;
    if (railEl) railEl.classList.add('is-dragging');
    if (body) body.classList.add('is-touch-scrollbar-dragging');
    onDragStart();
    scrubToClientY(clientY);
  }

  function endDrag(cancelled) {
    if (activeMode === null) return;
    activeMode = null;
    activePointerId = null;
    if (railEl) railEl.classList.remove('is-dragging');
    if (body) body.classList.remove('is-touch-scrollbar-dragging');
    onDragEnd(!!cancelled);
  }

  function onPointerDown(event) {
    if (event.button && event.button !== 0) return;
    if (activeMode === 'touch') return;
    event.preventDefault();
    event.stopPropagation();
    if (railEl && typeof railEl.setPointerCapture === 'function' && typeof event.pointerId === 'number') {
      try { railEl.setPointerCapture(event.pointerId); } catch (_err) {}
    }
    beginDrag('pointer', event.clientY, event.pointerId);
  }

  function onPointerMove(event) {
    if (activeMode !== 'pointer') return;
    if (activePointerId !== null && event.pointerId !== activePointerId) return;
    event.preventDefault();
    scrubToClientY(event.clientY);
  }

  function onPointerUp(event) {
    if (activeMode !== 'pointer') return;
    if (activePointerId !== null && event.pointerId !== activePointerId) return;
    endDrag(false);
  }

  function onPointerCancel() {
    if (activeMode !== 'pointer') return;
    endDrag(true);
  }

  function onTouchStart(event) {
    if (!event.touches || !event.touches.length) return;
    // Always preventDefault on the touch rail so iOS Safari does not start
    // native rubber-band scrolling even when pointerdown already started drag.
    event.preventDefault();
    event.stopPropagation();
    if (activeMode === null) {
      beginDrag('touch', event.touches[0].clientY, 'touch');
    }
  }

  function onTouchMove(event) {
    if (activeMode === null || !event.touches || !event.touches.length) return;
    event.preventDefault();
    if (activeMode === 'touch') {
      scrubToClientY(event.touches[0].clientY);
    }
  }

  function onTouchEnd() {
    if (activeMode !== 'touch') return;
    endDrag(false);
  }

  function onTouchCancel() {
    if (activeMode !== 'touch') return;
    endDrag(true);
  }

  var resizeObserver = null;
  var visualViewport = typeof window !== 'undefined' ? window.visualViewport : null;

  if (railEl) {
    railEl.addEventListener('pointerdown', onPointerDown);
    railEl.addEventListener('pointermove', onPointerMove);
    railEl.addEventListener('pointerup', onPointerUp);
    railEl.addEventListener('pointercancel', onPointerCancel);
    railEl.addEventListener('touchstart', onTouchStart, {passive: false});
    railEl.addEventListener('touchmove', onTouchMove, {passive: false});
    railEl.addEventListener('touchend', onTouchEnd, {passive: true});
    railEl.addEventListener('touchcancel', onTouchCancel, {passive: true});
  }

  if (scrollEl && typeof ResizeObserver === 'function') {
    try {
      resizeObserver = new ResizeObserver(function () {
        sync();
      });
      resizeObserver.observe(scrollEl);
    } catch (_err) {
      resizeObserver = null;
    }
  }

  if (visualViewport && typeof visualViewport.addEventListener === 'function') {
    visualViewport.addEventListener('resize', sync);
    visualViewport.addEventListener('scroll', sync);
  }

  return {
    sync: sync,
    isDragging: function () { return activeMode !== null; },
    endDrag: endDrag,
    containsTarget: function (target) {
      return !!(railEl && target && typeof railEl.contains === 'function' && railEl.contains(target));
    },
    destroy: function () {
      endDrag(true);
      if (railEl) {
        railEl.removeEventListener('pointerdown', onPointerDown);
        railEl.removeEventListener('pointermove', onPointerMove);
        railEl.removeEventListener('pointerup', onPointerUp);
        railEl.removeEventListener('pointercancel', onPointerCancel);
        railEl.removeEventListener('touchstart', onTouchStart);
        railEl.removeEventListener('touchmove', onTouchMove);
        railEl.removeEventListener('touchend', onTouchEnd);
        railEl.removeEventListener('touchcancel', onTouchCancel);
      }
      if (resizeObserver) {
        try { resizeObserver.disconnect(); } catch (_err) {}
        resizeObserver = null;
      }
      if (visualViewport && typeof visualViewport.removeEventListener === 'function') {
        visualViewport.removeEventListener('resize', sync);
        visualViewport.removeEventListener('scroll', sync);
      }
    },
  };
}
