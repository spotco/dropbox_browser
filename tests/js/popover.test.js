const path = require("node:path");
const { pathToFileURL } = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function loadUIPopover() {
  const abs = path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/popover.js");
  await import(pathToFileURL(abs).href);
  return globalThis.UIPopover;
}

function createFakeNode(tagName, doc, rect) {
  const classes = new Set();
  const attrs = new Map();
  const children = [];
  const node = {
    tagName: String(tagName || "DIV").toUpperCase(),
    ownerDocument: doc,
    parentNode: null,
    parentElement: null,
    children,
    hidden: false,
    id: "",
    className: "",
    style: {},
    isConnected: true,
    focused: false,
    classList: {
      add(...names) { names.forEach((n) => classes.add(n)); },
      remove(...names) { names.forEach((n) => classes.delete(n)); },
      contains(n) { return classes.has(n); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    hasAttribute(k) { return attrs.has(k); },
    removeAttribute(k) { attrs.delete(k); },
    appendChild(child) {
      if (child.parentNode && child.parentNode.removeChild) child.parentNode.removeChild(child);
      child.parentNode = node;
      child.parentElement = node;
      children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.parentNode && child.parentNode.removeChild) child.parentNode.removeChild(child);
      const idx = children.indexOf(ref);
      child.parentNode = node;
      child.parentElement = node;
      if (idx >= 0) children.splice(idx, 0, child);
      else children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) children.splice(idx, 1);
      child.parentNode = null;
      child.parentElement = null;
      return child;
    },
    contains(target) {
      if (target === node) return true;
      return children.some((c) => c === target || (c.contains && c.contains(target)));
    },
    getBoundingClientRect() {
      return rect || { left: 0, top: 0, right: 200, bottom: 120, width: 200, height: 120 };
    },
    focus() {
      node.focused = true;
      doc.activeElement = node;
    },
  };
  return node;
}

test("computePopoverPosition clamps wide popovers inside narrow mobile viewport", async () => {
  const UIPopover = await loadUIPopover();
  const pos = UIPopover.computePopoverPosition(
    { left: 150, right: 190, top: 200, bottom: 224, width: 40, height: 24 },
    { width: 392, height: 260 },
    { left: 0, top: 0, width: 390, height: 664 },
    { align: "start", margin: 8, gap: 6 },
  );
  assert.equal(pos.maxWidth, 374);
  assert.ok(pos.left >= 8, `left=${pos.left} should be >= 8`);
  assert.ok(pos.left + pos.maxWidth <= 390 - 8 + 1, "right edge stays inside viewport");
  assert.equal(pos.placement, "bottom");
  assert.equal(pos.top, 230);
});

test("computePopoverPosition flips above anchor and caps maxHeight to spaceAbove so it never covers trigger", async () => {
  const UIPopover = await loadUIPopover();
  const anchor = { left: 300, right: 380, top: 260, bottom: 288, width: 80, height: 28 };
  const pos = UIPopover.computePopoverPosition(
    anchor,
    { width: 220, height: 320 },
    { left: 0, top: 0, width: 390, height: 340 },
    { align: "end", margin: 8, gap: 4 },
  );
  assert.equal(pos.placement, "top");
  assert.ok(pos.top >= 8);
  assert.ok(
    pos.top + pos.maxHeight <= anchor.top - 4,
    `flipped popover bottom (${pos.top + pos.maxHeight}) must stay above anchor top (${anchor.top - 4})`,
  );
});

test("computePopoverPosition respects visualViewport offsets when zoomed/panned", async () => {
  const UIPopover = await loadUIPopover();
  const pos = UIPopover.computePopoverPosition(
    { left: 260, right: 340, top: 120, bottom: 148, width: 80, height: 28 },
    { width: 200, height: 140 },
    { left: 60, top: 40, width: 300, height: 420 },
    { align: "end", margin: 8, gap: 4 },
  );
  assert.ok(pos.left >= 68);
  assert.ok(pos.left + 200 <= 360 - 8);
  assert.equal(pos.top, 152);
});

test("computePopoverPosition caps maxHeight for tall popovers on short landscape viewports", async () => {
  const UIPopover = await loadUIPopover();
  const pos = UIPopover.computePopoverPosition(
    { left: 500, right: 620, top: 8, bottom: 36, width: 120, height: 28 },
    { width: 220, height: 420 },
    { left: 0, top: 0, width: 664, height: 340 },
    { align: "end", margin: 8, gap: 4 },
  );
  assert.equal(pos.placement, "bottom");
  assert.equal(pos.top, 40);
  assert.ok(pos.top + pos.maxHeight <= 340 - 8);
  assert.ok(pos.maxHeight >= 280);
});

test("isAnchorVisibleInViewport detects off-screen anchors cleanly", async () => {
  const UIPopover = await loadUIPopover();
  const vp = { left: 0, top: 0, width: 390, height: 664 };
  assert.equal(UIPopover.isAnchorVisibleInViewport({ left: 10, right: 80, top: 20, bottom: 50, width: 70, height: 30 }, vp), true);
  assert.equal(UIPopover.isAnchorVisibleInViewport({ left: -90, right: -10, top: 20, bottom: 50, width: 80, height: 30 }, vp), false);
  assert.equal(UIPopover.isAnchorVisibleInViewport({ left: 10, right: 80, top: 680, bottom: 710, width: 70, height: 30 }, vp), false);
  assert.equal(UIPopover.isAnchorVisibleInViewport({ left: 10, right: 10, top: 20, bottom: 20, width: 0, height: 0 }, vp), false);
});

test("UIPopover DOM lifecycle: portal fallback, focus restore on close, outside pointerdown, and closeIfInside", async () => {
  const prevDoc = global.document;
  const prevWin = global.window;
  const docListeners = new Map();
  const winListeners = new Map();
  const doc = {
    documentElement: { clientWidth: 390, clientHeight: 664 },
    activeElement: null,
    body: null,
    getElementById(id) {
      return doc.body.children.find((c) => c.id === id) || null;
    },
    createElement(tag) {
      return createFakeNode(tag, doc);
    },
    createComment() {
      return createFakeNode("#comment", doc);
    },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
  };
  const win = {
    document: doc,
    innerWidth: 390,
    innerHeight: 664,
    getComputedStyle() {
      return { overflowX: "visible", overflowY: "visible" };
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
  };
  doc.defaultView = win;
  doc.body = createFakeNode("BODY", doc);
  global.document = doc;
  global.window = win;

  try {
    const UIPopover = await loadUIPopover();
    const rowContainer = createFakeNode("TR", doc);
    const trigger = createFakeNode("BUTTON", doc, { left: 300, right: 370, top: 100, bottom: 128, width: 70, height: 28 });
    const panel = createFakeNode("DIV", doc, { left: 0, top: 0, right: 200, bottom: 140, width: 200, height: 140 });
    const insideBtn = createFakeNode("BUTTON", doc);
    panel.appendChild(insideBtn);
    rowContainer.appendChild(trigger);
    rowContainer.appendChild(panel);
    doc.body.appendChild(rowContainer);

    // No showPopover() on panel -> portal: false automatically falls back to body portal host.
    assert.equal(UIPopover.open({ panel, trigger, align: "end", portal: false, focusPanel: true }), true);
    assert.equal(UIPopover.isOpen(panel), true);
    assert.equal(trigger.getAttribute("aria-expanded"), "true");
    assert.equal(panel.parentNode.id, "ui-popover-host");
    assert.equal(doc.activeElement, panel);

    // Focus inside panel restores to trigger when closed.
    insideBtn.focus();
    assert.equal(UIPopover.close(panel), true);
    assert.equal(UIPopover.isOpen(panel), false);
    assert.equal(panel.parentNode, rowContainer);
    assert.equal(trigger.getAttribute("aria-expanded"), "false");
    assert.equal(doc.activeElement, trigger);
    assert.equal(panel.style.left, "");

    // Reopen and verify closeIfInside(rowContainer) closes portaled popover owned by trigger in rowContainer.
    assert.equal(UIPopover.open({ panel, trigger, align: "end", portal: false }), true);
    assert.equal(UIPopover.closeIfInside(rowContainer), true);
    assert.equal(UIPopover.isOpen(panel), false);
    assert.equal(panel.parentNode, rowContainer);

    // Reopen and verify outside pointerdown dismisses (critical for iOS WebKit non-clickable backgrounds).
    assert.equal(UIPopover.open({ panel, trigger, align: "end", portal: true }), true);
    const outsideNode = createFakeNode("MAIN", doc);
    (docListeners.get("pointerdown") || []).forEach((fn) => fn({ target: outsideNode }));
    assert.equal(UIPopover.isOpen(panel), false);
  } finally {
    if (prevDoc === undefined) delete global.document;
    else global.document = prevDoc;
    if (prevWin === undefined) delete global.window;
    else global.window = prevWin;
  }
});
