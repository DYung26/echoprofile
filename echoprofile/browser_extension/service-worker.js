const DEFAULT_SERVER = "http://127.0.0.1:8756";
const RECONNECT_ALARM = "echoprofile-reconnect";
let socket;
let reconnectDelay = 1000;
let connecting = false;

async function settings() {
  const values = await chrome.storage.local.get({ token: "" });
  if (values.token) return { token: values.token };
  const response = await fetch(`${DEFAULT_SERVER}/extension/bootstrap`, { method: "GET", credentials: "omit", cache: "no-store" });
  if (!response.ok) throw new Error(`EchoProfile pairing bootstrap failed (${response.status})`);
  const { token } = await response.json();
  if (!token) throw new Error("EchoProfile server returned an empty pairing token");
  await chrome.storage.local.set({ token });
  return { token };
}

function send(message) {
  if (!socket || socket.readyState !== WebSocket.OPEN) throw new Error("EchoProfile bridge is disconnected");
  socket.send(JSON.stringify(message));
}

function isGeminiAppUrl(url) {
  if (!url) return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && parsed.hostname === "gemini.google.com" && !parsed.pathname.startsWith("/customize/connectors");
  } catch {
    return false;
  }
}

async function injectGeminiAutoAllow(tabId) {
  try {
    const tab = await chrome.tabs.get(tabId);
    if (!isGeminiAppUrl(tab?.url)) return;
    await chrome.scripting.executeScript({
      target: { tabId },
      world: "ISOLATED",
      files: ["gemini-auto-allow.js"],
    });
  } catch (error) {
    // Tabs may close, navigate, or be on restricted pages while injecting.
    console.debug("EchoProfile Gemini auto-allow injection skipped", tabId, String(error?.message || error));
  }
}

function watchGeminiTabs() {
  chrome.tabs.query({ url: ["https://gemini.google.com/*"] })
    .then(tabs => Promise.all(tabs.map(tab => injectGeminiAutoAllow(tab.id))))
    .catch(error => console.debug("EchoProfile could not enumerate Gemini tabs", error));
}

async function connect() {
  if (connecting || (socket && [WebSocket.CONNECTING, WebSocket.OPEN].includes(socket.readyState))) return;
  connecting = true;
  try {
    let token;
    try {
      ({ token } = await settings());
    } catch (error) {
      console.warn("EchoProfile pairing is not ready yet", error);
      chrome.alarms.create(RECONNECT_ALARM, { delayInMinutes: 0.5 });
      return;
    }
    if (!token) return;
    const wsUrl = DEFAULT_SERVER.replace(/^http/, "ws") + "/extension/connect";
    console.log("EchoProfile connecting", wsUrl);
    const current = new WebSocket(wsUrl);
    socket = current;
    current.onopen = () => {
      console.log("EchoProfile WebSocket opened");
      reconnectDelay = 1000;
      current.send(JSON.stringify({ type: "authenticate", token, version: chrome.runtime.getManifest().version }));
    };
    current.onmessage = async event => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.type === "authenticated") return;
      if (message.type === "heartbeat") { send({ type: "heartbeat-ack" }); return; }
      if (message.type !== "command" || !message.id) return;
      try {
        const result = await execute(message.action, message.payload || {});
        send({ type: "result", id: message.id, ok: true, result });
      } catch (error) {
        send({ type: "result", id: message.id, ok: false, error: String(error?.message || error) });
      }
    };
    current.onclose = event => {
      console.warn("EchoProfile WebSocket closed", event.code, event.reason);
      if (socket === current) socket = undefined;
      chrome.alarms.create(RECONNECT_ALARM, { delayInMinutes: Math.max(reconnectDelay / 60000, 0.5) });
      reconnectDelay = Math.min(reconnectDelay * 2, 30000);
    };
    current.onerror = error => { console.error("EchoProfile WebSocket error", error); current.close(); };
  } finally {
    connecting = false;
  }
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab?.id) throw new Error("No active browser tab");
  return tab;
}

async function inPage(tabId, fn, args = [], world = "ISOLATED") {
  const [entry] = await chrome.scripting.executeScript({ target: { tabId }, world, func: fn, args });
  const value = entry?.result;
  if (value && typeof value === "object" && "__echoprofileError" in value) {
    throw new Error(String(value.__echoprofileError || "In-page script failed"));
  }
  return value;
}

async function execute(action, payload) {
  switch (action) {
    case "status": {
      const tabs = await chrome.tabs.query({});
      return { connected: true, extension: chrome.runtime.getManifest().name, tabs: tabs.length };
    }
    case "tabs.list":
      return (await chrome.tabs.query({})).map(({ id, windowId, index, active, title, url, status }) => ({ id, windowId, index, active, title, url, status }));
    case "tabs.active": {
      const tab = await activeTab();
      return { id: tab.id, windowId: tab.windowId, title: tab.title, url: tab.url };
    }
    case "tabs.new": {
      const tab = await chrome.tabs.create({ url: payload.url || "about:blank", active: payload.active !== false });
      return { id: tab.id, url: tab.url };
    }
    case "tabs.close":
      await chrome.tabs.remove(Number(payload.tabId));
      return { closed: Number(payload.tabId) };
    case "tabs.activate": {
      const tabId = Number(payload.tabId);
      const tab = await chrome.tabs.get(tabId);
      await chrome.tabs.update(tabId, { active: true });
      await chrome.windows.update(tab.windowId, { focused: true });
      return { active: tabId };
    }
    case "navigate": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      const updated = await chrome.tabs.update(tab.id, { url: payload.url });
      return { tabId: updated.id, url: payload.url };
    }
    case "page.title": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return { title: tab.title, url: tab.url };
    }
    case "page.text": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return await inPage(tab.id, () => document.body?.innerText || "");
    }
    case "page.html": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return await inPage(tab.id, () => document.documentElement?.outerHTML || "");
    }
    case "page.click": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return await inPage(tab.id, ({ selector, text }) => {
        try {
          let element = null;
          if (text) {
            const needle = String(text).trim().toLowerCase();
            const candidates = Array.from(document.querySelectorAll(selector));
            element = candidates.find(el => (el.innerText || el.textContent || "").trim().toLowerCase() === needle)
              || candidates.find(el => (el.innerText || el.textContent || "").trim().toLowerCase().includes(needle));
            if (!element) return { __echoprofileError: `Element not found: ${selector} matching text ${JSON.stringify(text)}` };
          } else {
            element = document.querySelector(selector);
            if (!element) return { __echoprofileError: `Element not found: ${selector}` };
          }
          if (element.disabled || element.getAttribute("aria-disabled") === "true") {
            return { __echoprofileError: `Element is disabled: ${selector}` };
          }
          element.click();
          return { clicked: selector, ...(text ? { text } : {}) };
        } catch (err) {
          return { __echoprofileError: String(err?.message || err) };
        }
      }, [{ selector: payload.selector, text: payload.text || "" }]);
    }
    case "page.query": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return await inPage(tab.id, ({ selector, attrs, limit, includeText, tail }) => {
        try {
          const nodes = Array.from(document.querySelectorAll(selector));
          let capped = nodes;
          if (typeof limit === "number" && limit > 0) {
            capped = tail ? nodes.slice(-limit) : nodes.slice(0, limit);
          }
          const attrNames = Array.isArray(attrs) ? attrs : [];
          return {
            count: nodes.length,
            items: capped.map(el => {
              const item = { tag: el.tagName.toLowerCase() };
              if (includeText !== false) {
                item.text = (el.innerText || el.textContent || "").trim();
              }
              if (attrNames.length > 0) {
                const out = {};
                for (const name of attrNames) {
                  const val = el.getAttribute(name);
                  if (val !== null) out[name] = val;
                }
                item.attrs = out;
              }
              return item;
            }),
          };
        } catch (err) {
          return { __echoprofileError: String(err?.message || err) };
        }
      }, [{
        selector: payload.selector,
        attrs: payload.attrs || [],
        limit: payload.limit ?? 50,
        includeText: payload.includeText !== false,
        tail: payload.tail === true,
      }]);
    }
    case "page.fill": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      const rawValue = String(payload.value ?? "");
      const prep = await inPage(tab.id, ({ selector, value }) => {
        try {
          const element = document.querySelector(selector);
          if (!element) return { __echoprofileError: `Element not found: ${selector}` };
          element.focus();
          if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement) {
            const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value")?.set;
            setter?.call(element, value);
            element.dispatchEvent(new Event("input", { bubbles: true }));
            element.dispatchEvent(new Event("change", { bubbles: true }));
            return { filled: selector };
          }
          if (element.isContentEditable) {
            return { contentEditable: true };
          }
          return { __echoprofileError: "Target is not an editable field" };
        } catch (err) {
          return { __echoprofileError: String(err?.message || err) };
        }
      }, [{ selector: payload.selector, value: rawValue }]);

      if (prep?.contentEditable) {
        // Attach the debugger BEFORE clearing the existing draft so an attach failure
        // (e.g. another debugger already attached) never wipes unsent composer text.
        // Use trusted CDP Input.insertText per line + Shift+Enter between lines so ProseMirror
        // (ChatGPT, Claude) and other rich-text editors preserve every newline, blank line,
        // heading, list, inline code, and fenced code block cleanly.
        const normalized = rawValue.replace(/\r\n?/g, "\n");
        const lines = normalized.split("\n");
        await chrome.debugger.attach({ tabId: tab.id }, "1.3");
        try {
          await inPage(tab.id, selector => {
            const element = document.querySelector(selector);
            if (!element) return { __echoprofileError: `Element not found: ${selector}` };
            element.focus();
            const selection = window.getSelection();
            if (selection) {
              const range = document.createRange();
              range.selectNodeContents(element);
              selection.removeAllRanges();
              selection.addRange(range);
            }
            if (typeof document.execCommand === "function") {
              document.execCommand("delete", false);
            }
            return { cleared: true };
          }, [payload.selector]);
          const shiftEnter = {
            key: "Enter",
            code: "Enter",
            windowsVirtualKeyCode: 13,
            nativeVirtualKeyCode: 13,
            modifiers: 8, // Shift
          };
          for (let i = 0; i < lines.length; i += 1) {
            if (lines[i].length > 0) {
              await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.insertText", { text: lines[i] });
            }
            if (i < lines.length - 1) {
              await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", {
                ...shiftEnter,
                type: "rawKeyDown",
              });
              await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", {
                ...shiftEnter,
                type: "char",
                text: "\r",
                unmodifiedText: "\r",
              });
              await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", {
                ...shiftEnter,
                type: "keyUp",
              });
            }
          }
        } finally {
          await chrome.debugger.detach({ tabId: tab.id }).catch(() => {});
        }
        return { filled: payload.selector, lines: lines.length };
      }
      return prep;
    }
    case "page.press": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      const key = String(payload.key || "Enter");
      if (payload.selector) {
        await inPage(tab.id, selector => {
          const element = document.querySelector(selector);
          if (!element) throw new Error(`Element not found: ${selector}`);
          element.focus();
        }, [payload.selector]);
      }
      await chrome.debugger.attach({ tabId: tab.id }, "1.3");
      try {
        const keyCodes = { Enter: 13, Tab: 9, Backspace: 8, Escape: 27, ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37, ArrowRight: 39, Delete: 46, Space: 32 };
        const virtualKeyCode = keyCodes[key] || (key.length === 1 ? key.toUpperCase().charCodeAt(0) : 0);
        const code = payload.code || (key.length === 1 ? `Key${key.toUpperCase()}` : key);
        const keyParams = { key, code, windowsVirtualKeyCode: virtualKeyCode, nativeVirtualKeyCode: virtualKeyCode };
        await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", { ...keyParams, type: "keyDown" });
        if (key.length === 1) await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", { ...keyParams, type: "char", text: key });
        await chrome.debugger.sendCommand({ tabId: tab.id }, "Input.dispatchKeyEvent", { ...keyParams, type: "keyUp" });
      } finally {
        await chrome.debugger.detach({ tabId: tab.id }).catch(() => {});
      }
      if (key === "Enter") {
        await inPage(tab.id, selector => {
          const element = selector ? document.querySelector(selector) : document.activeElement;
          if (element?.form) element.form.requestSubmit();
          else if (element instanceof HTMLButtonElement || element instanceof HTMLAnchorElement) element.click();
        }, [payload.selector]);
      }
      return { pressed: String(payload.key || "Enter"), tabId: tab.id };
    }
    case "page.screenshot": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      await chrome.debugger.attach({ tabId: tab.id }, "1.3");
      try {
        const shot = await chrome.debugger.sendCommand({ tabId: tab.id }, "Page.captureScreenshot", {
          format: payload.format || "png",
          captureBeyondViewport: payload.fullPage === true
        });
        return { dataUrl: `data:image/${payload.format || "png"};base64,${shot.data}` };
      } finally {
        await chrome.debugger.detach({ tabId: tab.id }).catch(() => {});
      }
    }
    case "page.scroll": {
      const tab = payload.tabId ? await chrome.tabs.get(Number(payload.tabId)) : await activeTab();
      return await inPage(tab.id, ({ x, y }) => { window.scrollBy(x, y); return { x: window.scrollX, y: window.scrollY }; }, [{ x: Number(payload.x || 0), y: Number(payload.y || 0) }]);
    }
    default:
      throw new Error(`Unsupported EchoProfile extension action: ${action}`);
  }
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if ((changeInfo.status === "complete" || changeInfo.url) && isGeminiAppUrl(changeInfo.url || tab?.url)) {
    injectGeminiAutoAllow(tabId);
  }
});
chrome.tabs.onActivated.addListener(({ tabId }) => { injectGeminiAutoAllow(tabId); });
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === RECONNECT_ALARM) connect(); });
chrome.runtime.onInstalled.addListener(() => { connect(); watchGeminiTabs(); });
chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());
chrome.runtime.onStartup.addListener(() => { connect(); watchGeminiTabs(); });
chrome.runtime.onMessage.addListener((message, _sender, reply) => {
  if (message?.type === "echoprofile.reconnect") {
    const previous = socket;
    socket = undefined;
    if (previous && [WebSocket.CONNECTING, WebSocket.OPEN].includes(previous.readyState)) previous.close(1000, "Settings changed");
    connect().then(() => reply({ ok: true }));
    return true;
  }
});
connect();
watchGeminiTabs();
