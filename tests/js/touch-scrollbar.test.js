const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const touchScrollbarModuleUrl = pathToFileURL(
  path.resolve(__dirname, "../../dropbox_browser/assets/js/browse/touch-scrollbar.js"),
).href;

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(cls) { set.add(cls); },
    remove(cls) { set.delete(cls); },
    contains(cls) { return set.has(cls); },
  };
}

function makeFakeElement(initialClasses = []) {
  const listeners = new Map();
  const attrs = new Map();
  return {
    classList: makeClassList(initialClasses),
    style: {},
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) || null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners.has(type)) return;
      listeners.set(type, listeners.get(type).filter((item) => item !== fn));
    },
    dispatch(type, event) {
      for (const fn of listeners.get(type) || []) {
        fn(event);
      }
    },
    setPointerCapture() {},
    contains(target) { return target === this; },
  };
}

test("computeTouchScrollbarGeometry clamps to visualViewport and hides when non-scrollable", async () => {
  const mod = await import(touchScrollbarModuleUrl);

  const hidden = mod.computeTouchScrollbarGeometry({
    rectTop: 85,
    rectHeight: 400,
    scrollTop: 0,
    scrollHeight: 400,
    clientHeight: 400,
    viewportHeight: 664,
  });
  assert.equal(hidden.visible, false);

  const visible = mod.computeTouchScrollbarGeometry({
    rectTop: 85,
    rectHeight: 500,
    scrollTop: 450000,
    scrollHeight: 900400,
    clientHeight: 400,
    viewportHeight: 520,
  });
  assert.equal(visible.visible, true);
  assert.equal(visible.railTop, 91);
  // Clamped to viewportHeight (520) rather than rectTop + rectHeight (585).
  assert.equal(visible.railHeight, 520 - 91 - 18);
  assert.equal(visible.thumbHeight, 48);
  assert.equal(visible.thumbTop, Math.round(0.5 * visible.travel));
});

test("createTouchScrollbarController handles iOS touch + pointer events without double-scrubbing and reacts to ResizeObserver", async () => {
  const mod = await import(touchScrollbarModuleUrl);

  const railEl = makeFakeElement(["browse-touch-scrollbar", "hidden"]);
  const thumbEl = makeFakeElement(["browse-touch-scrollbar-thumb"]);
  const body = makeFakeElement([]);
  const scrollEl = {
    scrollTop: 0,
    scrollHeight: 100000,
    clientHeight: 400,
    _rect: { top: 85, height: 400 },
    getBoundingClientRect() { return this._rect; },
  };

  let resizeCallback = null;
  const prevResizeObserver = global.ResizeObserver;
  const prevWindow = global.window;
  global.ResizeObserver = class {
    constructor(cb) { resizeCallback = cb; }
    observe() {}
    disconnect() {}
  };
  global.window = { innerHeight: 800, visualViewport: null };

  let scrubCount = 0;
  let dragStarts = 0;
  let dragEnds = 0;

  try {
    const controller = mod.createTouchScrollbarController({
      railEl,
      thumbEl,
      scrollEl,
      body,
      isEnabled: () => true,
      onDragStart: () => { dragStarts += 1; },
      onScrub: () => { scrubCount += 1; },
      onDragEnd: () => { dragEnds += 1; },
    });

    controller.sync();
    assert.equal(railEl.classList.contains("hidden"), false);
    assert.equal(railEl.style.height, "376px");

    // Simulate bottom panel minimizing -> <main> grows -> ResizeObserver fires.
    scrollEl._rect = { top: 85, height: 620 };
    scrollEl.clientHeight = 620;
    assert.ok(resizeCallback);
    resizeCallback();
    assert.equal(railEl.style.height, "596px");

    // Simulate pointerdown followed by iOS touchstart + touchmove:
    // touchstart/touchmove call preventDefault() but MUST NOT double-scrub.
    let touchStartPrevented = false;
    let touchMovePrevented = false;
    railEl.dispatch("pointerdown", {
      button: 0,
      pointerId: 7,
      pointerType: "touch",
      clientY: 200,
      preventDefault() {},
      stopPropagation() {},
    });
    assert.equal(dragStarts, 1);
    assert.equal(scrubCount, 1);
    assert.equal(controller.isDragging(), true);

    railEl.dispatch("touchstart", {
      touches: [{ clientY: 200 }],
      preventDefault() { touchStartPrevented = true; },
      stopPropagation() {},
    });
    railEl.dispatch("touchmove", {
      touches: [{ clientY: 350 }],
      preventDefault() { touchMovePrevented = true; },
    });
    assert.equal(touchStartPrevented, true);
    assert.equal(touchMovePrevented, true);
    assert.equal(scrubCount, 1, "touchmove must not double-scrub while pointer drag is active");

    railEl.dispatch("pointermove", {
      pointerId: 7,
      clientY: 400,
      preventDefault() {},
    });
    assert.equal(scrubCount, 2);
    assert.ok(scrollEl.scrollTop > 40000);

    railEl.dispatch("pointerup", { pointerId: 7 });
    assert.equal(controller.isDragging(), false);
    assert.equal(dragEnds, 1);

    // Pure touchstart/touchmove/touchend fallback (when pointer events don't fire).
    railEl.dispatch("touchstart", {
      touches: [{ clientY: 500 }],
      preventDefault() {},
      stopPropagation() {},
    });
    assert.equal(controller.isDragging(), true);
    assert.equal(dragStarts, 2);
    railEl.dispatch("touchmove", {
      touches: [{ clientY: 600 }],
      preventDefault() {},
    });
    railEl.dispatch("touchend", {});
    assert.equal(controller.isDragging(), false);
    assert.equal(dragEnds, 2);

    controller.destroy();
  } finally {
    global.ResizeObserver = prevResizeObserver;
    global.window = prevWindow;
  }
});
