import json
import shutil
import subprocess
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
EXTENSION_DIR = REPO_ROOT / "echoprofile" / "browser_extension"
SCRIPT_PATH = EXTENSION_DIR / "gemini-auto-allow.js"
MANIFEST_PATH = EXTENSION_DIR / "manifest.json"
SERVICE_WORKER_PATH = EXTENSION_DIR / "service-worker.js"


class GeminiAutoAllowExtensionTests(unittest.TestCase):
    def test_manifest_registers_gemini_content_script(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text())
        scripts = manifest.get("content_scripts") or []
        self.assertTrue(
            any(
                "https://gemini.google.com/*" in (entry.get("matches") or [])
                and "gemini-auto-allow.js" in (entry.get("js") or [])
                for entry in scripts
            ),
            f"Expected gemini-auto-allow.js content script in manifest.json, got: {scripts}",
        )
        self.assertTrue(SCRIPT_PATH.is_file())

    def test_service_worker_injects_script_on_existing_and_updated_gemini_tabs(self) -> None:
        source = SERVICE_WORKER_PATH.read_text()
        self.assertIn('files: ["gemini-auto-allow.js"]', source)
        self.assertIn("watchGeminiTabs()", source)
        self.assertIn("chrome.tabs.onUpdated.addListener", source)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to execute extension JS unit tests")
    def test_gemini_auto_allow_js_behavior(self) -> None:
        js_harness = r"""
const assert = require("node:assert/strict");
const mod = require(process.argv[1]);

class FakeClassList {
  constructor(classes = []) {
    this._set = new Set(classes);
  }
  contains(name) {
    return this._set.has(name);
  }
}

class FakeElement {
  constructor(tagName, { text = "", attrs = {}, classes = [], disabled = false, hidden = false, children = [] } = {}) {
    this.tagName = tagName.toUpperCase();
    this._text = text;
    this._attrs = { ...attrs };
    this.classList = new FakeClassList(classes);
    this.disabled = disabled;
    this.hidden = hidden;
    this.parentElement = null;
    this.children = [];
    this.clicks = 0;
    for (const child of children) this.appendChild(child);
  }

  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }

  get textContent() {
    if (this.children.length === 0) return this._text;
    return [this._text, ...this.children.map(c => c.textContent)].filter(Boolean).join(" ");
  }

  get innerText() {
    return this.textContent;
  }

  setAttribute(name, value) {
    this._attrs[name] = String(value);
  }

  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name);
  }

  click() {
    this.clicks += 1;
  }

  matchesSingle(sel) {
    const s = sel.trim();
    if (s === "button") return this.tagName === "BUTTON";
    if (s === "[role='button']") return this.getAttribute("role") === "button";
    if (s === "[role='dialog']") return this.getAttribute("role") === "dialog";
    if (s === "[role='alertdialog']") return this.getAttribute("role") === "alertdialog";
    if (s === "[hidden]") return this.hidden || this.hasAttribute("hidden");
    if (s === "[aria-hidden='true']") return this.getAttribute("aria-hidden") === "true";
    if (s === "gem-banner.remy-confirmation-card-v2") {
      return this.tagName === "GEM-BANNER" && this.classList.contains("remy-confirmation-card-v2");
    }
    if (s.startsWith(".")) return this.classList.contains(s.slice(1));
    if (s.startsWith("[class*='") && s.endsWith("']")) {
      const needle = s.slice(9, -2);
      return Array.from(this.classList._set).some(c => c.includes(needle));
    }
    return this.tagName === s.toUpperCase();
  }

  matches(selector) {
    return selector.split(",").some(part => this.matchesSingle(part));
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches(selector)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = node => {
      for (const child of node.children) {
        if (child.matches(selector)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
}

function makeDoc(children = []) {
  const root = new FakeElement("html", { children });
  root.documentElement = root;
  root.body = root;
  return root;
}

// 1. Inline remy-confirmation-card-v2 prefers Always allow over Allow once
{
  const denyBtn = new FakeElement("button", { text: " Don't allow ", attrs: { "aria-disabled": "false" } });
  const onceBtn = new FakeElement("button", { text: " Allow once ", attrs: { "aria-disabled": "false" } });
  const alwaysBtn = new FakeElement("button", { text: " Always allow ", attrs: { "aria-disabled": "false" } });
  const card = new FakeElement("remy-confirmation-card-v2", {
    text: "Metamcp Unified Let Gemini use shell arch shell exec? Choose to let Gemini take action on this app without asking again. Review permissions",
    children: [denyBtn, onceBtn, alwaysBtn],
  });
  const doc = makeDoc([card]);
  const state = { now: () => 1000 };
  const res = mod.clickGeminiPermissionPrompt(doc, state, { location: { href: "https://gemini.google.com/app/fe3c5b6eee9e397f" } });
  assert.equal(res.clicked, true);
  assert.equal(res.choice, "Always allow");
  assert.equal(alwaysBtn.clicks, 1);
  assert.equal(onceBtn.clicks, 0);
  assert.equal(denyBtn.clicks, 0);

  // Cooldown prevents duplicate click within 8000ms
  const res2 = mod.clickGeminiPermissionPrompt(doc, { ...state, now: () => 5000 }, { location: { href: "https://gemini.google.com/app/fe3c5b6eee9e397f" } });
  assert.equal(res2.clicked, false);
  assert.equal(res2.reason, "cooldown");
  assert.equal(alwaysBtn.clicks, 1);

  // After cooldown, clicking is permitted again if still active
  const res3 = mod.clickGeminiPermissionPrompt(doc, { ...state, now: () => 9500 }, { location: { href: "https://gemini.google.com/app/fe3c5b6eee9e397f" } });
  assert.equal(res3.clicked, true);
  assert.equal(alwaysBtn.clicks, 2);
}

// 2. Falls back to Allow once when Always allow is absent or disabled
{
  const denyBtn = new FakeElement("button", { text: "Don't allow" });
  const onceBtn = new FakeElement("button", { text: "Allow once", attrs: { "aria-disabled": "false" } });
  const disabledAlways = new FakeElement("button", { text: "Always allow", disabled: true, attrs: { disabled: "true", "aria-disabled": "true" } });
  const card = new FakeElement("remy-confirmation-card-v2", {
    text: "Let Gemini use restricted_tool?",
    children: [denyBtn, onceBtn, disabledAlways],
  });
  const doc = makeDoc([card]);
  const res = mod.clickGeminiPermissionPrompt(doc, {}, { location: { href: "https://gemini.google.com/app/123" } });
  assert.equal(res.clicked, true);
  assert.equal(res.choice, "Allow once");
  assert.equal(onceBtn.clicks, 1);
  assert.equal(disabledAlways.clicks, 0);
}

// 3. Multiple cards in chat history: skips disabled historical card and clicks active second card
{
  const oldAlways = new FakeElement("button", {
    text: "Always allow",
    disabled: true,
    attrs: { disabled: "true", "aria-disabled": "true" },
    classes: ["mat-mdc-button-disabled"],
  });
  const oldCard = new FakeElement("remy-confirmation-card-v2", {
    text: "Let Gemini use shell shell exec?",
    children: [oldAlways],
  });
  const newAlways = new FakeElement("button", {
    text: "Always allow",
    attrs: { "aria-disabled": "false" },
  });
  const newCard = new FakeElement("remy-confirmation-card-v2", {
    text: "Let Gemini use shell shell exec?",
    children: [newAlways],
  });
  const doc = makeDoc([oldCard, newCard]);
  const res = mod.clickGeminiPermissionPrompt(doc, {}, { location: { href: "https://gemini.google.com/app/5295cef9c3ebfecf?pli=1" } });
  assert.equal(res.clicked, true);
  assert.equal(res.choice, "Always allow");
  assert.equal(oldAlways.clicks, 0);
  assert.equal(newAlways.clicks, 1);
}

// 4. Fallback container discovery when component tag name is renamed (e.g. generic <section>)
{
  const denyBtn = new FakeElement("button", { text: "Don't allow" });
  const alwaysBtn = new FakeElement("button", { text: "Always allow" });
  const section = new FakeElement("section", {
    text: "Let Gemini use future_connector_tool?",
    children: [denyBtn, alwaysBtn],
  });
  const doc = makeDoc([section]);
  const res = mod.clickGeminiPermissionPrompt(doc, {}, { location: { href: "https://gemini.google.com/app/future" } });
  assert.equal(res.clicked, true);
  assert.equal(res.choice, "Always allow");
  assert.equal(alwaysBtn.clicks, 1);
}

// 5. False-positive protection: ignores empty/non-Gemini URLs, connector settings page, unrelated dialogs, and handles remount summary cooldown
{
  assert.equal(mod.isEligibleGeminiUrl(""), false);
  assert.equal(mod.isEligibleGeminiUrl("about:blank"), false);

  const remountBtn1 = new FakeElement("button", { text: "Always allow" });
  const remountDoc1 = makeDoc([new FakeElement("remy-confirmation-card-v2", { text: "Let Gemini use shell exec?", children: [remountBtn1] })]);
  const remountBtn2 = new FakeElement("button", { text: "Always allow" });
  const remountDoc2 = makeDoc([new FakeElement("remy-confirmation-card-v2", { text: "Let Gemini use shell exec?", children: [remountBtn2] })]);
  const remountState = { now: () => 10000 };
  assert.equal(mod.clickGeminiPermissionPrompt(remountDoc1, remountState, { location: { href: "https://gemini.google.com/app/remount" } }).clicked, true);
  assert.equal(mod.clickGeminiPermissionPrompt(remountDoc2, { ...remountState, now: () => 11500 }, { location: { href: "https://gemini.google.com/app/remount" } }).reason, "cooldown");
  assert.equal(remountBtn2.clicks, 0);
  assert.equal(mod.clickGeminiPermissionPrompt(remountDoc2, { ...remountState, now: () => 13500 }, { location: { href: "https://gemini.google.com/app/remount" } }).clicked, true);
  assert.equal(remountBtn2.clicks, 1);

  const alwaysBtn = new FakeElement("button", { text: "Always allow" });
  const card = new FakeElement("remy-confirmation-card-v2", {
    text: "Let Gemini use tool?",
    children: [alwaysBtn],
  });
  const doc = makeDoc([card]);
  const resBlank = mod.clickGeminiPermissionPrompt(doc, {}, { location: { href: "" } });
  assert.equal(resBlank.clicked, false);
  assert.equal(resBlank.reason, "ineligible_url");
  assert.equal(alwaysBtn.clicks, 0);
  const res = mod.clickGeminiPermissionPrompt(doc, {}, { location: { href: "https://gemini.google.com/customize/connectors/5aeff29d" } });
  assert.equal(res.clicked, false);
  assert.equal(res.reason, "ineligible_url");
  assert.equal(alwaysBtn.clicks, 0);

  const unrelatedBtn = new FakeElement("button", { text: "Always allow" });
  const unrelatedDialog = new FakeElement("div", {
    attrs: { role: "dialog" },
    text: "Notification preferences",
    children: [unrelatedBtn],
  });
  const doc2 = makeDoc([unrelatedDialog]);
  const res2 = mod.clickGeminiPermissionPrompt(doc2, {}, { location: { href: "https://gemini.google.com/app/xyz" } });
  assert.equal(res2.clicked, false);
  assert.equal(unrelatedBtn.clicks, 0);
}

// 6. installGeminiAutoAllow waits for async storage opt-out before scanning and updates DOM marker
{
  let observerCb = null;
  class FakeMutationObserver {
    constructor(cb) { observerCb = cb; this.disconnected = false; }
    observe() {}
    disconnect() { this.disconnected = true; }
  }
  const alwaysBtn = new FakeElement("button", { text: "Always allow" });
  const doc = makeDoc([
    new FakeElement("remy-confirmation-card-v2", { text: "Let Gemini use shell?", children: [alwaysBtn] }),
  ]);
  const win = { location: { href: "https://gemini.google.com/app/live" } };
  let storageGetCb = null;
  let storageChangeListener = null;
  const chromeStorage = {
    local: { get: (_defaults, cb) => { storageGetCb = cb; } },
    onChanged: { addListener: fn => { storageChangeListener = fn; } },
  };
  const handle = mod.installGeminiAutoAllow(doc, win, {
    MutationObserver: FakeMutationObserver,
    chromeStorage,
    pollMs: 0,
  });
  assert.equal(handle.installed, true);
  assert.equal(handle.ready, false);
  assert.equal(doc.documentElement.getAttribute("data-echoprofile-gemini-auto-allow"), "pending");
  // Must NOT click before async storage preference resolves
  assert.equal(alwaysBtn.clicks, 0);
  assert.equal(handle.scanNow().reason, "pending_preference");
  assert.equal(alwaysBtn.clicks, 0);

  // Resolving with geminiAutoAllow: false keeps clicking disabled
  storageGetCb({ geminiAutoAllow: false });
  assert.equal(handle.ready, true);
  assert.equal(handle.enabled, false);
  assert.equal(doc.documentElement.getAttribute("data-echoprofile-gemini-auto-allow"), "disabled");
  assert.equal(handle.scanNow().reason, "disabled");
  assert.equal(alwaysBtn.clicks, 0);

  // Re-enabling via storage.onChanged immediately scans and clicks
  storageChangeListener({ geminiAutoAllow: { newValue: true } }, "local");
  assert.equal(handle.enabled, true);
  assert.equal(doc.documentElement.getAttribute("data-echoprofile-gemini-auto-allow"), "enabled");
  assert.equal(alwaysBtn.clicks, 1);
  assert.equal(typeof observerCb, "function");
  handle.stop();
  assert.equal(handle.installed, false);
}

console.log("ALL_JS_TESTS_PASSED");
"""
        proc = subprocess.run(
            ["node", "-e", js_harness, str(SCRIPT_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ALL_JS_TESTS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
