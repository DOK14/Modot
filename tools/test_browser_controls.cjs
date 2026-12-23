// Regression tests for built-in browser control handling in desktop/browser-view.cjs:
// 1. Enter keypress dispatches a '\r' char event for HTML form submission.
// 2. Zero-size / hidden / disabled buttons return structured ok:false errors instead of ok:true.
// 3. set_value on combobox wrappers resolves inner inputs without throwing Illegal invocation.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const file = path.resolve(__dirname, "../desktop/browser-view.cjs");
const src = fs.readFileSync(file, "utf8");

// 1. Verify Enter keypress emits '\r' (via keyDown or char) in cdpDispatchInputSteps
const enterBlockMatch = src.match(/(?:const isEnter=def\.key==='Enter'&&!\(modifiers&6\);[\s\S]*?if\(isEnter\)\{[\s\S]*?\}|if\(def\.key==='Enter'&&!\(modifiers&6\)\)\{[\s\S]*?\})/);
assert.ok(enterBlockMatch, "Enter keypress must dispatch a carriage-return keyDown or char event");
assert.ok(enterBlockMatch[0].includes("text:'\\r'"), "Enter event must send carriage return");

// 2. Execute the exact page-side action function from cdpAct against realistic DOM stubs
const findElMatch = src.match(/const FIND_EL_JS=`([^`]+)`;/);
const findElCode = findElMatch ? findElMatch[1] : "";
const actionFnMatch = src.match(/const outcome=await wc\.mainFrame\.executeJavaScript\(`(\(\(elId,action,value(?:,supported)?\)=>\{[\s\S]*?\}\))\(\$\{JSON\.stringify\(elId\)\}/);
assert.ok(actionFnMatch, "Could not extract page-side action function from browser-view.cjs");
const expandedActionSrc = actionFnMatch[1].replace("${FIND_EL_JS}", findElCode);
const pageActionFn = vm.runInNewContext(expandedActionSrc, makeDomSandbox());

function makeDomSandbox() {
  class FakeElement {
    constructor(tag, { rect = { left: 10, top: 20, width: 100, height: 32 }, display = "block", visibility = "visible", disabled = false, readOnly = false, isContentEditable = false, value = "", type = "text", children = [] } = {}) {
      this.tagName = tag.toUpperCase();
      this._rect = rect;
      this._style = { display, visibility };
      this.disabled = disabled;
      this.readOnly = readOnly;
      this.isContentEditable = isContentEditable;
      this._value = value;
      this.type = type;
      this.children = children;
      this.textContent = "";
      this.clicked = 0;
      this.focused = 0;
      this.events = [];
      this.attrs = {};
    }
    getBoundingClientRect() { return this._rect; }
    getAttribute(k) { return this.attrs[k] ?? null; }
    click() { this.clicked++; }
    focus() { this.focused++; }
    dispatchEvent(ev) { this.events.push(ev.type); return true; }
    querySelector() { return this.children[0] || null; }
  }
  class HTMLInputElement extends FakeElement {
    constructor(opts) { super("input", opts); }
    get value() { return this._value; }
    set value(v) {
      if (!(this instanceof HTMLInputElement)) throw new TypeError("Illegal invocation");
      this._value = String(v);
    }
  }
  class HTMLTextAreaElement extends FakeElement {
    constructor(opts) { super("textarea", opts); }
    get value() { return this._value; }
    set value(v) {
      if (!(this instanceof HTMLTextAreaElement)) throw new TypeError("Illegal invocation");
      this._value = String(v);
    }
  }
  class HTMLSelectElement extends FakeElement {
    constructor(opts) { super("select", opts); }
    get value() { return this._value; }
    set value(v) { this._value = String(v); }
  }
  class Event { constructor(type, opts) { this.type = type; this.opts = opts; } }

  const innerInput = new HTMLInputElement({ rect: { left: 20, top: 30, width: 200, height: 32 } });
  const comboboxDiv = new FakeElement("div", { rect: { left: 15, top: 25, width: 220, height: 36 }, children: [innerInput] });
  const plainDiv = new FakeElement("div", { rect: { left: 15, top: 25, width: 220, height: 36 } });
  const editableDiv = new FakeElement("div", { rect: { left: 15, top: 25, width: 220, height: 36 }, isContentEditable: true });
  const zeroBtn = new FakeElement("button", { rect: { left: 0, top: 0, width: 0, height: 0 } });
  const hiddenBtn = new FakeElement("button", { rect: { left: 10, top: 10, width: 80, height: 30 }, visibility: "hidden" });
  const disabledBtn = new FakeElement("button", { rect: { left: 10, top: 10, width: 80, height: 30 }, disabled: true });
  const visibleBtn = new FakeElement("button", { rect: { left: 10, top: 10, width: 80, height: 30 } });

  const registry = {
    combo: comboboxDiv,
    plain: plainDiv,
    editable: editableDiv,
    zero: zeroBtn,
    hidden: hiddenBtn,
    disabled: disabledBtn,
    visible: visibleBtn,
  };

  const winObj = {
    innerWidth: 960,
    innerHeight: 600,
    HTMLInputElement,
    HTMLTextAreaElement,
    HTMLSelectElement,
    getComputedStyle: (el) => el._style,
  };
  return {
    HTMLInputElement,
    HTMLTextAreaElement,
    HTMLSelectElement,
    Event,
    CSS: { escape: (s) => s },
    window: winObj,
    getComputedStyle: (el) => el._style,
    document: {
      querySelector: (sel) => {
        const m = sel.match(/data-modot-el="([^"]+)"/);
        return m ? registry[m[1]] || null : null;
      },
    },
    __nodes: registry,
    __innerInput: innerInput,
  };
}

// Re-run with exposed nodes so we can inspect side effects
const box = makeDomSandbox();
const act = vm.runInNewContext(expandedActionSrc, box);

// Combobox div wrapping an <input> must set the inner input cleanly (no Illegal invocation!)
const rCombo = act("combo", "set_value", "Wikipedia");
assert.equal(rCombo.ok, true, JSON.stringify(rCombo));
assert.equal(rCombo.verifiedValue, "Wikipedia");
assert.equal(rCombo.valueMatched, true);
assert.equal(box.__innerInput._value, "Wikipedia");
assert.deepEqual(box.__innerInput.events, ["input", "change"]);

// Non-editable plain div must return structured not_editable error (never Illegal invocation!)
const rPlain = act("plain", "set_value", "hello");
assert.equal(rPlain.ok, false);
assert.equal(rPlain.errorCode, "not_editable");

// contenteditable div must succeed cleanly
const rEdit = act("editable", "set_value", "draft text");
assert.equal(rEdit.ok, true);
assert.equal(rEdit.verifiedValue, "draft text");
assert.equal(box.__nodes.editable.textContent, "draft text");

// 0x0 button must return ok:false element_not_visible and NOT click
const rZero = act("zero", "invoke", "");
assert.equal(rZero.ok, false);
assert.equal(rZero.errorCode, "element_not_visible");
assert.equal(box.__nodes.zero.clicked, 0);

// visibility:hidden button must return ok:false element_not_visible
const rHidden = act("hidden", "invoke", "");
assert.equal(rHidden.ok, false);
assert.equal(rHidden.errorCode, "element_not_visible");
assert.equal(box.__nodes.hidden.clicked, 0);

// disabled button must return ok:false element_disabled
const rDisabled = act("disabled", "invoke", "");
assert.equal(rDisabled.ok, false);
assert.equal(rDisabled.errorCode, "element_disabled");
assert.equal(box.__nodes.disabled.clicked, 0);

// normal visible button succeeds and clicks once
const rVisible = act("visible", "invoke", "");
assert.equal(rVisible.ok, true);
assert.equal(box.__nodes.visible.clicked, 1);

console.log("PASS browser-view controls: Enter char('\\r'), combobox set_value, contenteditable, 0x0/hidden/disabled invoke rejection");
