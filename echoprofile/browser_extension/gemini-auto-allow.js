(() => {
  const PERMISSION_CONTAINER_SELECTOR = [
    "remy-confirmation-card-v2",
    "remy-confirmation-card",
    "gem-banner.remy-confirmation-card-v2",
    "gem-banner",
    "action-card",
    "[role='dialog']",
    "[role='alertdialog']",
    "mat-dialog-container",
    ".mat-mdc-dialog-container",
    ".cdk-overlay-pane",
  ].join(", ");

  const FALLBACK_ANCESTOR_SELECTOR = [
    "remy-confirmation-card-v2",
    "remy-confirmation-card",
    "gem-banner",
    "action-card",
    "[role='dialog']",
    "[role='alertdialog']",
    "mat-dialog-container",
    ".mat-mdc-dialog-container",
    ".cdk-overlay-pane",
    "section",
    "article",
    "[class*='confirmation']",
    "[class*='permission']",
    "[class*='banner']",
  ].join(", ");

  const BUTTON_SELECTOR = "button, [role='button']";
  const ALWAYS_ALLOW_LABEL = "always allow";
  const ALLOW_ONCE_LABEL = "allow once";
  const DENY_LABELS = new Set(["don't allow", "do not allow", "deny", "decline"]);
  const DEFAULT_COOLDOWN_MS = 8000;
  const DEFAULT_SUMMARY_COOLDOWN_MS = 3000;
  const DEFAULT_POLL_MS = 1500;
  const MAX_HISTORY = 25;

  function normalizeText(value) {
    return String(value || "").replace(/\s+/g, " ").trim().toLowerCase();
  }

  function getButtonLabel(button) {
    if (!button) return "";
    const text = normalizeText(button.innerText || button.textContent || "");
    if (text) return text;
    return normalizeText(button.getAttribute?.("aria-label") || "");
  }

  function isButtonEnabledAndVisible(button, win) {
    if (!button) return false;
    if (button.disabled === true) return false;
    if (typeof button.hasAttribute === "function" && button.hasAttribute("disabled")) return false;
    const ariaDisabled = normalizeText(button.getAttribute?.("aria-disabled") || "");
    if (ariaDisabled === "true") return false;
    if (button.classList?.contains("mat-mdc-button-disabled")) return false;
    if (button.hidden === true) return false;
    if (typeof button.closest === "function" && button.closest("[hidden], [aria-hidden='true']")) {
      return false;
    }
    if (win && typeof win.getComputedStyle === "function") {
      try {
        const style = win.getComputedStyle(button);
        if (style && (style.display === "none" || style.visibility === "hidden")) return false;
      } catch {
        // Ignore computed style errors on synthetic/detached elements.
      }
    }
    return true;
  }

  function isGeminiConfirmationTag(element) {
    const tag = normalizeText(element?.tagName || "");
    return tag === "remy-confirmation-card-v2" || tag === "remy-confirmation-card";
  }

  function hasPermissionContext(container, buttons) {
    if (!container) return false;
    if (isGeminiConfirmationTag(container)) return true;

    const labels = new Set(buttons.map(getButtonLabel));
    for (const deny of DENY_LABELS) {
      if (labels.has(deny)) return true;
    }

    const text = normalizeText(container.innerText || container.textContent || "");
    if (/\blet gemini (?:use|take action|access|run)\b/i.test(text)) return true;
    if (/\breview permissions\b/i.test(text)) return true;
    if (/\bwithout asking again\b/i.test(text)) return true;
    if (/\b(?:tool|connector|app)\b/.test(text) && /\bpermission\b/.test(text)) return true;
    return false;
  }

  function extractPromptSummary(container) {
    const text = String(container?.innerText || container?.textContent || "")
      .replace(/\s+/g, " ")
      .trim();
    const match = text.match(/Let Gemini use [^?]+\?/i);
    return match ? match[0] : text.slice(0, 120);
  }

  function pickActionInContainer(container, win) {
    if (!container || typeof container.querySelectorAll !== "function") return null;
    const buttons = Array.from(container.querySelectorAll(BUTTON_SELECTOR));
    if (buttons.length === 0) return null;
    if (!hasPermissionContext(container, buttons)) return null;

    let alwaysAllow = null;
    let allowOnce = null;
    for (const button of buttons) {
      if (!isButtonEnabledAndVisible(button, win)) continue;
      const label = getButtonLabel(button);
      if (label === ALWAYS_ALLOW_LABEL && !alwaysAllow) {
        alwaysAllow = button;
      } else if (label === ALLOW_ONCE_LABEL && !allowOnce) {
        allowOnce = button;
      }
    }

    if (alwaysAllow) {
      return {
        button: alwaysAllow,
        container,
        choice: "Always allow",
        summary: extractPromptSummary(container),
      };
    }
    if (allowOnce) {
      return {
        button: allowOnce,
        container,
        choice: "Allow once",
        summary: extractPromptSummary(container),
      };
    }
    return null;
  }

  function findGeminiPermissionAction(root, win) {
    if (!root || typeof root.querySelectorAll !== "function") return null;

    const containers = Array.from(root.querySelectorAll(PERMISSION_CONTAINER_SELECTOR));
    for (const container of containers) {
      const action = pickActionInContainer(container, win);
      if (action) return action;
    }

    // Fallback: if Google renames confirmation card tags, locate enabled Always allow / Allow once
    // buttons and validate their enclosing card/section context.
    const checked = new Set();
    const buttons = Array.from(root.querySelectorAll(BUTTON_SELECTOR));
    for (const button of buttons) {
      if (!isButtonEnabledAndVisible(button, win)) continue;
      const label = getButtonLabel(button);
      if (label !== ALWAYS_ALLOW_LABEL && label !== ALLOW_ONCE_LABEL) continue;
      const container =
        (typeof button.closest === "function" && button.closest(FALLBACK_ANCESTOR_SELECTOR)) ||
        button.parentElement?.parentElement ||
        button.parentElement;
      if (!container || checked.has(container)) continue;
      checked.add(container);
      const action = pickActionInContainer(container, win);
      if (action) return action;
    }

    return null;
  }

  function isEligibleGeminiUrl(href) {
    if (!href) return false;
    try {
      const parsed = new URL(href);
      if (parsed.hostname !== "gemini.google.com") return false;
      if (parsed.pathname.startsWith("/customize/connectors")) return false;
      return true;
    } catch {
      return false;
    }
  }

  function clickGeminiPermissionPrompt(root, state = {}, win = undefined) {
    const now = typeof state.now === "function" ? state.now() : Date.now();
    const cooldownMs = Number.isFinite(state.cooldownMs) ? state.cooldownMs : DEFAULT_COOLDOWN_MS;
    const summaryCooldownMs = Number.isFinite(state.summaryCooldownMs)
      ? state.summaryCooldownMs
      : DEFAULT_SUMMARY_COOLDOWN_MS;
    const clickedAt = state.clickedAt || new WeakMap();
    const clickedSummaries = state.clickedSummaries || new Map();
    state.clickedAt = clickedAt;
    state.clickedSummaries = clickedSummaries;

    if (state.enabled === false) {
      return { clicked: false, reason: "disabled" };
    }
    if (win?.location && !isEligibleGeminiUrl(win.location.href || "")) {
      return { clicked: false, reason: "ineligible_url" };
    }

    const action = findGeminiPermissionAction(root, win);
    if (!action) {
      return { clicked: false, reason: "not_found" };
    }

    const lastButtonClick = clickedAt.get(action.button);
    const lastContainerClick = clickedAt.get(action.container);
    const summaryKey = normalizeText(action.summary);
    const lastSummaryClick = summaryKey ? clickedSummaries.get(summaryKey) : undefined;
    if (
      (lastButtonClick !== undefined && now - lastButtonClick < cooldownMs) ||
      (lastContainerClick !== undefined && now - lastContainerClick < cooldownMs) ||
      (lastSummaryClick !== undefined && now - lastSummaryClick < summaryCooldownMs)
    ) {
      return { clicked: false, reason: "cooldown", choice: action.choice };
    }

    clickedAt.set(action.button, now);
    clickedAt.set(action.container, now);
    if (summaryKey) {
      clickedSummaries.set(summaryKey, now);
      if (clickedSummaries.size > MAX_HISTORY) {
        const oldestKey = clickedSummaries.keys().next().value;
        if (oldestKey !== undefined) clickedSummaries.delete(oldestKey);
      }
    }
    action.button.click();

    const record = {
      choice: action.choice,
      summary: action.summary,
      at: now,
    };
    state.clicks = (state.clicks || 0) + 1;
    state.lastClicked = record;
    state.lastClickedAt = now;
    if (!Array.isArray(state.history)) state.history = [];
    state.history.push(record);
    if (state.history.length > MAX_HISTORY) {
      state.history.splice(0, state.history.length - MAX_HISTORY);
    }

    return { clicked: true, ...record };
  }

  function setAutoAllowDomMarker(doc, value) {
    try {
      doc?.documentElement?.setAttribute?.("data-echoprofile-gemini-auto-allow", value);
    } catch {
      // Ignore marker errors on synthetic documents without setAttribute.
    }
  }

  function installGeminiAutoAllow(doc = globalThis.document, win = globalThis.window, options = {}) {
    if (!doc || !win) return null;
    if (win.__echoprofileGeminiAutoAllow?.installed) {
      win.__echoprofileGeminiAutoAllow.scanNow();
      return win.__echoprofileGeminiAutoAllow;
    }

    const chromeStorage = options.chromeStorage || globalThis.chrome?.storage;
    const hasAsyncStorage = Boolean(chromeStorage?.local?.get);

    const state = {
      installed: true,
      ready: !hasAsyncStorage,
      enabled: !hasAsyncStorage,
      clicks: 0,
      history: [],
      lastClicked: null,
      lastClickedAt: null,
      clickedAt: new WeakMap(),
      cooldownMs: options.cooldownMs ?? DEFAULT_COOLDOWN_MS,
      pollMs: options.pollMs ?? DEFAULT_POLL_MS,
      scanNow: () => {
        if (!state.ready) {
          return { clicked: false, reason: "pending_preference" };
        }
        const result = clickGeminiPermissionPrompt(doc, state, win);
        if (result.clicked) {
          console.info(
            `EchoProfile: auto-clicked Gemini permission "${result.choice}" (${result.summary || "tool prompt"})`
          );
        }
        return result;
      },
      stop: () => {
        if (observer) observer.disconnect();
        if (pollTimer !== null) clearInterval(pollTimer);
        if (debounceTimer !== null) clearTimeout(debounceTimer);
        state.installed = false;
      },
    };

    setAutoAllowDomMarker(doc, state.ready ? (state.enabled ? "enabled" : "disabled") : "pending");

    let debounceTimer = null;
    const scheduleScan = () => {
      if (!state.ready || !state.enabled) return;
      if (debounceTimer !== null) return;
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        state.scanNow();
      }, 60);
    };

    const MutationObserverCtor = options.MutationObserver || win.MutationObserver || globalThis.MutationObserver;
    let observer = null;
    if (typeof MutationObserverCtor === "function" && (doc.documentElement || doc.body)) {
      observer = new MutationObserverCtor(() => scheduleScan());
      observer.observe(doc.documentElement || doc.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["disabled", "aria-disabled", "class", "hidden", "aria-hidden", "style"],
      });
    }

    const pollTimer =
      state.pollMs > 0
        ? setInterval(() => {
            if (state.ready && state.enabled) state.scanNow();
          }, state.pollMs)
        : null;

    if (hasAsyncStorage) {
      try {
        chromeStorage.local.get({ geminiAutoAllow: true }, values => {
          state.ready = true;
          state.enabled = values?.geminiAutoAllow !== false;
          setAutoAllowDomMarker(doc, state.enabled ? "enabled" : "disabled");
          if (state.enabled) state.scanNow();
        });
      } catch {
        // If reading storage fails synchronously, fall back to enabled.
        state.ready = true;
        state.enabled = true;
        setAutoAllowDomMarker(doc, "enabled");
      }
    }
    if (chromeStorage?.onChanged?.addListener) {
      try {
        chromeStorage.onChanged.addListener((changes, area) => {
          if (area === "local" && changes.geminiAutoAllow) {
            state.ready = true;
            state.enabled = changes.geminiAutoAllow.newValue !== false;
            setAutoAllowDomMarker(doc, state.enabled ? "enabled" : "disabled");
            if (state.enabled) state.scanNow();
          }
        });
      } catch {
        // Ignore storage listener errors in non-extension contexts.
      }
    }

    win.__echoprofileGeminiAutoAllow = state;
    if (state.ready && state.enabled) {
      state.scanNow();
    }
    return state;
  }

  const exported = {
    PERMISSION_CONTAINER_SELECTOR,
    normalizeText,
    getButtonLabel,
    isButtonEnabledAndVisible,
    hasPermissionContext,
    findGeminiPermissionAction,
    isEligibleGeminiUrl,
    clickGeminiPermissionPrompt,
    installGeminiAutoAllow,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }

  if (typeof globalThis.window !== "undefined" && typeof globalThis.document !== "undefined") {
    if (isEligibleGeminiUrl(globalThis.window.location?.href || "")) {
      installGeminiAutoAllow(globalThis.document, globalThis.window);
    }
  }
})();
