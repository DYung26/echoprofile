"""Direct CLI client for EchoProfile's extension-backed browser control API."""
from __future__ import annotations

import base64
import json
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from echoprofile.config import Config, load_config
from echoprofile.mcp_server import ACTION_MAP, PROTOCOL_VERSION
from echoprofile.routing import resolve_base_url, resolve_mcp_http_url
from echoprofile.tab_urls import find_reusable_tab, is_reusable_url

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_PLAYBOOKS_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "maestro" / "browser-playbooks.json"

_DEFAULT_SITE_SELECTORS: dict[str, dict[str, Any]] = {
    "chatgpt": {
        "composer": [
            "div[data-composer-markdown][contenteditable='true']",
            "div.ProseMirror[contenteditable='true']",
            "div[role='textbox'][contenteditable='true']",
            "#prompt-textarea",
            "textarea[data-id='root']",
        ],
        "send": [
            "button[data-testid='send-button']",
            "button[aria-label='Send prompt']",
            "button[aria-label='Send']",
        ],
        "stop_pattern": r'data-testid="stop-button"|aria-label="Stop streaming"',
        "composer_pattern": r'data-composer-markdown|ProseMirror|role="textbox"|id="prompt-textarea"',
    },
    "claude": {
        "composer": [
            "div[data-testid='chat-input'][contenteditable='true']",
            "div.ProseMirror[contenteditable='true']",
            "div[contenteditable='true'][aria-label*='Claude']",
            "fieldset div[contenteditable='true']",
        ],
        "send": [
            "button[data-testid='chat-input-send']",
            "button[aria-label='Send message']",
            "button[aria-label='Send Message']",
        ],
        "stop_pattern": r'data-testid="chat-input-stop"|aria-label="Stop response"|aria-label="Stop Response"',
        "composer_pattern": r'data-testid="chat-input"|ProseMirror|aria-label="[^"]*Claude',
    },
    "gemini": {
        "composer": [
            "div.ql-editor[contenteditable='true']",
            "rich-textarea div[contenteditable='true']",
            "div[role='textbox'][aria-label*='Gemini']",
        ],
        "send": [
            "button[aria-label='Send message']",
            "button.send-button",
        ],
        "stop_pattern": r'aria-label="Stop response"|aria-label="Stop Response"',
        "composer_pattern": r'ql-editor|rich-textarea|aria-label="Enter a prompt for Gemini"',
    },
}

_GEMINI_AT_MENTION_ITEM_SELECTOR = ".cdk-overlay-container button.at-mentions-v2-item[role='menuitem']"
_GEMINI_CONNECTOR_CHIP_SELECTOR = "div.ql-editor span.inline-chip"
_GEMINI_FOLLOW_UP_BUTTON_SELECTOR = "button.follow-up-button"
_GEMINI_AUTO_ALLOW_OPT_OUT_SELECTOR = (
    "html[data-echoprofile-gemini-auto-allow='disabled'], "
    "html[data-echoprofile-gemini-auto-allow='pending']"
)
_GEMINI_ENABLED_BTN_SUFFIX = " button:not([disabled]):not([aria-disabled='true']):not(.mat-mdc-button-disabled)"
_GEMINI_CARD_ENABLED_BUTTON_SELECTOR = (
    f"remy-confirmation-card-v2{_GEMINI_ENABLED_BTN_SUFFIX}, "
    f"remy-confirmation-card{_GEMINI_ENABLED_BTN_SUFFIX}, "
    f"gem-banner.remy-confirmation-card-v2{_GEMINI_ENABLED_BTN_SUFFIX}"
)
_GEMINI_MODAL_CONTAINER_SELECTORS = (
    "[role='dialog']",
    "[role='alertdialog']",
    "mat-dialog-container",
    ".mat-mdc-dialog-container",
)
_GEMINI_PERMISSION_CONTEXT_RE = re.compile(
    r"\blet gemini (?:use|take action|access|run)\b|\breview permissions\b|\bwithout asking again\b|\bdon't allow\b",
    re.IGNORECASE,
)


class ExtensionClientError(RuntimeError):
    """Raised when an EchoProfile extension action fails."""


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []
        self._current_href: str | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href")
            if href:
                self._current_href = href
                self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_href is not None:
            text = " ".join("".join(self._text_parts).split())
            self.links.append({"href": self._current_href, "text": text})
            self._current_href = None
            self._text_parts = []


_HTML_VOID_ELEMENTS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)


class _AssistantMessageExtractor(HTMLParser):
    """Extract text content of assistant reply elements (ChatGPT & Claude)."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []
        self._depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if self._depth > 0:
            if tag_lower not in _HTML_VOID_ELEMENTS:
                self._depth += 1
            if tag_lower in {"p", "br", "li", "div", "pre", "h1", "h2", "h3", "h4"}:
                self._parts.append("\n")
            return
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if (
            attr_map.get("data-message-author-role") == "assistant"
            or attr_map.get("data-testid") == "assistant-message"
            or "data-dil-response" in attr_map
            or "font-claude-response" in cls
            or "font-claude-message" in cls
            or tag_lower == "message-content"
            or "model-response-text" in cls
        ):
            self._depth = 1
            self._parts = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth > 0 and tag.lower() == "br":
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._depth > 0:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._depth > 0:
            self._depth -= 1
            if self._depth == 0:
                text = "".join(self._parts).strip()
                text = re.sub(r"\n{3,}", "\n\n", text)
                if text:
                    self.messages.append(text)
                self._parts = []


def extract_links_from_html(html: str, pattern: str | None = None) -> list[dict[str, str]]:
    parser = _LinkExtractor()
    parser.feed(html)
    regex = re.compile(pattern) if pattern else None
    seen: set[str] = set()
    results: list[dict[str, str]] = []
    for item in parser.links:
        href = item["href"]
        if regex and not (regex.search(href) or regex.search(item["text"])):
            continue
        if href in seen:
            continue
        seen.add(href)
        results.append(item)
    return results


def extract_assistant_messages(html: str) -> list[str]:
    parser = _AssistantMessageExtractor()
    parser.feed(html)
    return parser.messages


def extract_chatgpt_replies_from_text(text: str) -> list[str]:
    """Extract assistant reply blocks from ChatGPT's compact innerText (`ChatGPT said:`)."""
    if not text or "ChatGPT said:" not in text:
        return []
    parts = text.split("ChatGPT said:")[1:]
    replies: list[str] = []
    stop_markers = (
        "\nYou said:",
        "\nChatGPT can make mistakes.",
        "\nLatest response",
    )
    for part in parts:
        chunk = part
        for marker in stop_markers:
            idx = chunk.find(marker)
            if idx != -1:
                chunk = chunk[:idx]
        cleaned = chunk.strip()
        if cleaned:
            replies.append(cleaned)
    return replies


def load_site_selectors(site: str, playbooks_path: Path | None = None) -> dict[str, Any]:
    site_key = site.strip().lower()
    base = dict(_DEFAULT_SITE_SELECTORS.get(site_key, _DEFAULT_SITE_SELECTORS["chatgpt"]))
    path = playbooks_path or _PLAYBOOKS_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for pb in data.get("playbooks", []):
            if pb.get("site") == site_key and pb.get("action") == "send_prompt":
                selectors = pb.get("selectors") or {}
                if selectors.get("composer"):
                    base["composer"] = list(selectors["composer"])
                if selectors.get("send_button"):
                    base["send"] = list(selectors["send_button"])
                break
    except (OSError, ValueError, TypeError):
        pass
    return base


def is_local_base_url(base_url: str, config: Config) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    config_host = (urlparse(config.base_url).hostname or "").lower()
    return host in _LOCAL_HOSTS or (bool(host) and host == config_host)


def _parse_mcp_http_payload(response: httpx.Response) -> dict[str, Any]:
    text = response.text.strip()
    if not text:
        raise ExtensionClientError(f"Empty response from EchoProfile extension MCP HTTP ({response.status_code})")
    if text.startswith("{") or text.startswith("["):
        data = response.json()
        return data[0] if isinstance(data, list) and data else data
    # Handle SSE stream format (`data: {...}`)
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    raise ExtensionClientError(f"Unrecognized MCP HTTP response: {text[:200]}")


class ExtensionClient:
    """Calls EchoProfile extension actions via direct local API or remote HTTP MCP."""

    def __init__(
        self,
        config: Config | None = None,
        *,
        device: str | None = None,
        mcp_port: int | None = None,
        timeout: float = 45.0,
    ) -> None:
        self.config = config or load_config()
        self.base_url = resolve_base_url(self.config, device).rstrip("/")
        self.mcp_http_url = resolve_mcp_http_url(self.base_url, mcp_port)
        self.timeout = timeout

    def status(self) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=min(self.timeout, 10.0)) as client:
                response = client.get(f"{self.base_url}/extension/status")
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as error:
            raise ExtensionClientError(f"Could not reach EchoProfile server at {self.base_url}: {error}") from error

    def _call_local_action(self, action: str, payload: dict[str, Any]) -> Any:
        with httpx.Client(timeout=self.timeout) as client:
            response = client.post(
                f"{self.base_url}/extension/action",
                json={"action": action, "payload": payload},
                headers={"Authorization": f"Bearer {self.config.extension_token}"},
            )
            if response.status_code >= 400:
                try:
                    detail = response.json().get("detail", response.text)
                except Exception:
                    detail = response.text
                raise ExtensionClientError(f"Extension action {action!r} failed ({response.status_code}): {detail}")
            return response.json()

    def _call_remote_mcp(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(self.mcp_http_url, json=body, headers=headers)
        except httpx.HTTPError as error:
            raise ExtensionClientError(
                f"Could not reach remote EchoProfile extension HTTP bridge at {self.mcp_http_url}: {error}"
            ) from error
        if response.status_code >= 400:
            raise ExtensionClientError(
                f"Remote EchoProfile extension HTTP bridge returned {response.status_code} at {self.mcp_http_url}"
            )
        rpc = _parse_mcp_http_payload(response)
        if "error" in rpc:
            err = rpc["error"]
            raise ExtensionClientError(f"Remote extension MCP error: {err.get('message', err)}")
        result = rpc.get("result") or {}
        content = result.get("content") or []
        if result.get("isError"):
            message = content[0].get("text", "Tool execution failed") if content else "Tool execution failed"
            raise ExtensionClientError(f"Remote extension tool {tool_name!r} failed: {message}")
        if not content:
            return None
        first = content[0]
        if first.get("type") == "image":
            mime = first.get("mimeType", "image/png")
            data = first.get("data", "")
            return {"dataUrl": f"data:{mime};base64,{data}", "mimeType": mime, "data": data}
        text = first.get("text", "")
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return text

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = {k: v for k, v in (arguments or {}).items() if v is not None}
        if tool_name == "browser_status":
            return self.status()
        if tool_name not in ACTION_MAP:
            raise ExtensionClientError(f"Unknown EchoProfile extension tool: {tool_name}")
        if is_local_base_url(self.base_url, self.config) and self.config.extension_token:
            action, payload_builder = ACTION_MAP[tool_name]
            return self._call_local_action(action, payload_builder(args))
        return self._call_remote_mcp(tool_name, args)

    def open_or_reuse_tab(
        self,
        url: str = "about:blank",
        *,
        active: bool = True,
        reuse_existing: bool = True,
    ) -> dict[str, Any]:
        """Open url in a tab, reusing and focusing an existing matching tab when available."""
        if reuse_existing and is_reusable_url(url):
            tabs = self.call("tabs_list")
            if isinstance(tabs, list):
                matched = find_reusable_tab(tabs, url)
                if matched is not None and matched.get("id") is not None:
                    tab_id = int(matched["id"])
                    if active:
                        self.call("activate_tab", {"tab_id": tab_id})
                    return {
                        "id": tab_id,
                        "url": matched.get("url") or url,
                        "reused": True,
                    }
        payload: dict[str, Any] = {"url": url, "active": active}
        if not reuse_existing:
            payload["reuse_existing"] = False
        created = self.call("new_tab", payload)
        if isinstance(created, dict):
            return {**created, "reused": bool(created.get("reused", False))}
        return {"url": url, "reused": False}

    def screenshot_bytes(
        self,
        *,
        tab_id: int | None = None,
        fmt: str = "png",
        full_page: bool = False,
    ) -> tuple[bytes, str]:
        result = self.call("page_screenshot", {"tab_id": tab_id, "format": fmt, "full_page": full_page})
        if isinstance(result, dict) and isinstance(result.get("data"), str):
            return base64.b64decode(result["data"]), result.get("mimeType", f"image/{fmt}")
        if isinstance(result, dict) and isinstance(result.get("dataUrl"), str):
            header, encoded = result["dataUrl"].split(",", 1)
            mime = header[5:].split(";", 1)[0]
            return base64.b64decode(encoded), mime
        raise ExtensionClientError("Unexpected screenshot response payload")

    def query(
        self,
        selector: str,
        *,
        attrs: list[str] | None = None,
        limit: int = 50,
        include_text: bool = True,
        tail: bool = False,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "page_query",
            {
                "selector": selector,
                "attrs": attrs or [],
                "limit": limit,
                "include_text": include_text,
                "tail": tail,
                "tab_id": tab_id,
            },
        )

    def _try_query(
        self,
        selector: str,
        *,
        attrs: list[str] | None = None,
        limit: int = 50,
        include_text: bool = True,
        tail: bool = False,
        tab_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Use fast in-page page.query when supported, returning None if remote extension is older."""
        try:
            result = self.query(selector, attrs=attrs, limit=limit, include_text=include_text, tail=tail, tab_id=tab_id)
            return result if isinstance(result, dict) and "count" in result else None
        except ExtensionClientError:
            return None

    def links(self, *, tab_id: int | None = None, pattern: str | None = None) -> list[dict[str, str]]:
        queried = self._try_query("a[href]", attrs=["href"], limit=0, include_text=True, tab_id=tab_id)
        if queried is not None:
            regex = re.compile(pattern) if pattern else None
            seen: set[str] = set()
            results: list[dict[str, str]] = []
            for item in queried.get("items", []):
                href = (item.get("attrs") or {}).get("href", "")
                text = " ".join(str(item.get("text") or "").split())
                if not href or href in seen:
                    continue
                if regex and not (regex.search(href) or regex.search(text)):
                    continue
                seen.add(href)
                results.append({"href": href, "text": text})
            return results
        html = self.call("page_html", {"tab_id": tab_id})
        if not isinstance(html, str):
            raise ExtensionClientError("Expected HTML string from page_html")
        return extract_links_from_html(html, pattern=pattern)

    def wait_for_selector(
        self,
        selector: str,
        *,
        present: bool = True,
        tab_id: int | None = None,
        timeout: float = 120.0,
        interval: float = 0.8,
        fallback_html_pattern: str | None = None,
    ) -> bool:
        deadline = time.monotonic() + timeout
        use_query = True
        regex = re.compile(fallback_html_pattern) if fallback_html_pattern else None
        while True:
            if use_query:
                queried = self._try_query(selector, limit=1, include_text=False, tab_id=tab_id)
                if queried is not None:
                    matched = int(queried.get("count", 0)) > 0
                    if matched == present:
                        return True
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(interval)
                    continue
                use_query = False
            if regex is None:
                raise ExtensionClientError(f"Remote extension does not support page.query for selector {selector!r}")
            html = self.call("page_html", {"tab_id": tab_id})
            matched = isinstance(html, str) and bool(regex.search(html))
            if matched == present:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    def wait_for_html(
        self,
        pattern: str,
        *,
        present: bool = True,
        tab_id: int | None = None,
        timeout: float = 120.0,
        interval: float = 1.0,
    ) -> bool:
        regex = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while True:
            html = self.call("page_html", {"tab_id": tab_id})
            matched = isinstance(html, str) and bool(regex.search(html))
            if matched == present:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    def _attach_gemini_connector(
        self,
        *,
        tab_id: int | None,
        composer_selector: str,
        prompt: str,
        connector_query: str,
    ) -> tuple[bool, str | None]:
        """Attach a Gemini Web @-mention connector (e.g. MetaMCP) via `@` + filter keystrokes + menu click.

        Inserts `prompt + "\\n\\n@"` via `page_fill`, types `connector_query` one character at a time
        via `page_press` so Quill's mention popup filters to the connector, clicks the matching
        `.cdk-overlay-container button.at-mentions-v2-item[role='menuitem']` by exact text, and
        verifies the resulting `span.inline-chip` inside `div.ql-editor`. If the connector menu does
        not appear or chip verification fails, falls back cleanly by re-filling the plain `prompt`
        without the trailing `@` trigger. Raises `ExtensionClientError` if composer filling fails.
        """
        query = connector_query.strip().lstrip("@")
        if not query:
            filled = self.call("page_fill", {"selector": composer_selector, "value": prompt, "tab_id": tab_id})
            if not (isinstance(filled, dict) and filled.get("filled")):
                raise ExtensionClientError(f"page_fill returned empty result for {composer_selector!r}")
            return False, None

        trigger_prompt = f"{prompt.rstrip()}\n\n@"
        filled = self.call("page_fill", {"selector": composer_selector, "value": trigger_prompt, "tab_id": tab_id})
        if not (isinstance(filled, dict) and filled.get("filled")):
            raise ExtensionClientError(f"page_fill returned empty result for {composer_selector!r}")
        time.sleep(0.5)
        for ch in query:
            self.call("page_press", {"key": ch, "selector": composer_selector, "tab_id": tab_id})
            time.sleep(0.12)

        menu_deadline = time.monotonic() + 3.5
        while time.monotonic() < menu_deadline:
            q = self._try_query(
                _GEMINI_AT_MENTION_ITEM_SELECTOR,
                attrs=["aria-label"],
                limit=10,
                include_text=True,
                tab_id=tab_id,
            )
            if q and int(q.get("count", 0)) > 0:
                items = [it for it in (q.get("items") or []) if isinstance(it, dict)]
                chosen = next(
                    (
                        it
                        for it in items
                        if query.lower()
                        in (
                            str((it.get("attrs") or {}).get("aria-label") or "")
                            + " "
                            + str(it.get("text") or "")
                        ).lower()
                    ),
                    None,
                )
                if chosen is not None:
                    first_line = str(chosen.get("text") or "").splitlines()[0].strip() if chosen.get("text") else ""
                    matched_label = (
                        str((chosen.get("attrs") or {}).get("aria-label") or "").strip()
                        or first_line
                        or query
                    )
                    click_args: dict[str, Any] = {
                        "selector": _GEMINI_AT_MENTION_ITEM_SELECTOR,
                        "tab_id": tab_id,
                    }
                    if first_line:
                        click_args["text"] = first_line
                    try:
                        clicked = self.call("page_click", click_args)
                        if isinstance(clicked, dict) and clicked.get("clicked"):
                            time.sleep(0.6)
                            chip_q = self._try_query(
                                _GEMINI_CONNECTOR_CHIP_SELECTOR,
                                limit=5,
                                include_text=True,
                                tab_id=tab_id,
                            )
                            if chip_q and int(chip_q.get("count", 0)) > 0:
                                return True, matched_label
                    except ExtensionClientError:
                        pass
            time.sleep(0.25)

        # Fallback: dismiss any open overlay and restore the clean prompt without trailing `@<query>`.
        try:
            self.call("page_press", {"key": "Escape", "tab_id": tab_id})
        except ExtensionClientError:
            pass
        restored = self.call("page_fill", {"selector": composer_selector, "value": prompt, "tab_id": tab_id})
        if not (isinstance(restored, dict) and restored.get("filled")):
            raise ExtensionClientError(f"Fallback page_fill failed for {composer_selector!r}")
        return False, None

    def _composer_has_unsent_draft(self, tab_id: int, composers: list[str]) -> bool:
        """Return True if any composer in tab_id currently holds unsent non-empty draft text."""
        for selector in composers:
            try:
                queried = self.call(
                    "page_query",
                    {
                        "selector": selector,
                        "attrs": ["value"],
                        "limit": 1,
                        "include_text": True,
                        "tab_id": tab_id,
                    },
                )
            except ExtensionClientError:
                continue
            if not isinstance(queried, dict):
                continue
            for item in queried.get("items") or []:
                if not isinstance(item, dict):
                    continue
                text_val = str(item.get("text") or "").strip()
                attrs = item.get("attrs") if isinstance(item.get("attrs"), dict) else {}
                input_val = str(attrs.get("value") or "").strip()
                if text_val or input_val:
                    return True
        return False

    @staticmethod
    def _pick_permission_choice(items: list[Any]) -> str | None:
        available: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attrs") or {}
            if attrs.get("disabled") is not None or str(attrs.get("aria-disabled") or "").lower() == "true":
                continue
            if "mat-mdc-button-disabled" in str(attrs.get("class") or "").split():
                continue
            raw_label = str(item.get("text") or attrs.get("aria-label") or "")
            label = " ".join(raw_label.split()).lower()
            if label in {"always allow", "allow once"}:
                available.add(label)
        if "always allow" in available:
            return "Always allow"
        if "allow once" in available:
            return "Allow once"
        return None

    def auto_allow_gemini_permissions(self, *, tab_id: int | None = None) -> dict[str, Any] | None:
        """Click an active Gemini Web tool-permission prompt, preferring Always allow over Allow once.

        Honors the extension's ``geminiAutoAllow`` opt-out marker on ``<html>`` and scopes
        every click to the exact validated Gemini confirmation container.
        """
        opt_out = self._try_query(
            _GEMINI_AUTO_ALLOW_OPT_OUT_SELECTOR,
            limit=1,
            include_text=False,
            tab_id=tab_id,
        )
        if opt_out and int(opt_out.get("count", 0)) > 0:
            return None

        # 1. Dedicated Gemini confirmation cards (inherently scoped to Gemini tool permissions).
        card_buttons = self._try_query(
            _GEMINI_CARD_ENABLED_BUTTON_SELECTOR,
            attrs=["aria-label", "disabled", "aria-disabled", "class"],
            limit=50,
            include_text=True,
            tail=True,
            tab_id=tab_id,
        )
        if card_buttons and int(card_buttons.get("count", 0)) > 0:
            choice = self._pick_permission_choice(card_buttons.get("items") or [])
            if choice:
                clicked = self.call(
                    "page_click",
                    {
                        "selector": _GEMINI_CARD_ENABLED_BUTTON_SELECTOR,
                        "text": choice,
                        "tab_id": tab_id,
                    },
                )
                return {"clicked": choice, "tab_id": tab_id, "result": clicked}

        # 2. Modal dialog fallback: validate and click strictly within the same modal container selector.
        for modal_selector in _GEMINI_MODAL_CONTAINER_SELECTORS:
            modals = self._try_query(
                modal_selector,
                limit=5,
                include_text=True,
                tail=True,
                tab_id=tab_id,
            )
            if not modals or int(modals.get("count", 0)) != 1:
                continue
            modal_items = modals.get("items") or []
            if not modal_items or not _GEMINI_PERMISSION_CONTEXT_RE.search(str(modal_items[0].get("text") or "")):
                continue
            modal_button_selector = f"{modal_selector}{_GEMINI_ENABLED_BTN_SUFFIX}"
            modal_buttons = self._try_query(
                modal_button_selector,
                attrs=["aria-label", "disabled", "aria-disabled", "class"],
                limit=20,
                include_text=True,
                tail=True,
                tab_id=tab_id,
            )
            if not modal_buttons or int(modal_buttons.get("count", 0)) == 0:
                continue
            choice = self._pick_permission_choice(modal_buttons.get("items") or [])
            if choice:
                clicked = self.call(
                    "page_click",
                    {
                        "selector": modal_button_selector,
                        "text": choice,
                        "tab_id": tab_id,
                    },
                )
                return {"clicked": choice, "tab_id": tab_id, "result": clicked}

        return None

    def send_prompt(
        self,
        prompt: str,
        *,
        url: str | None = None,
        tab_id: int | None = None,
        new_tab: bool = False,
        force_new_tab: bool = False,
        site: str = "chatgpt",
        composer_selectors: list[str] | None = None,
        send_selectors: list[str] | None = None,
        stop_pattern: str | None = None,
        attach_connector: str | None = None,
        wait: bool = True,
        timeout: float = 180.0,
        interval: float = 1.5,
    ) -> dict[str, Any]:
        site_cfg = load_site_selectors(site)
        site_key = site.strip().lower()
        composers = composer_selectors or site_cfg["composer"]
        sends = send_selectors or site_cfg["send"]
        stop_re = re.compile(stop_pattern or site_cfg["stop_pattern"])
        if site_key == "claude":
            assistant_selector = (
                "[data-testid='assistant-message'], .font-claude-response, "
                ".font-claude-message, [data-message-author-role='assistant']"
            )
            stop_selector = (
                "button[data-testid='chat-input-stop'], "
                "button[aria-label='Stop response'], button[aria-label='Stop Response']"
            )
        elif site_key == "gemini":
            assistant_selector = "model-response message-content, .model-response-text"
            stop_selector = "button[aria-label='Stop response'], button[aria-label='Stop Response']"
        else:
            assistant_selector = "[data-dil-response], [data-message-author-role='assistant']"
            stop_selector = (
                "button[data-testid='stop-button'], button[aria-label='Stop streaming'], "
                "button[aria-label='Stop response'], button[aria-label='Stop Response']"
            )

        target_tab_id = tab_id
        if url:
            if new_tab:
                created = self.open_or_reuse_tab(
                    url,
                    active=True,
                    reuse_existing=not force_new_tab,
                )
                target_tab_id = created.get("id") if isinstance(created, dict) else target_tab_id
                if (
                    isinstance(created, dict)
                    and created.get("reused")
                    and target_tab_id is not None
                    and self._composer_has_unsent_draft(target_tab_id, composers)
                ):
                    fresh = self.open_or_reuse_tab(url, active=True, reuse_existing=False)
                    target_tab_id = fresh.get("id") if isinstance(fresh, dict) else target_tab_id
            else:
                nav = self.call("navigate", {"url": url, "tab_id": target_tab_id})
                if isinstance(nav, dict) and nav.get("tabId") is not None:
                    target_tab_id = nav["tabId"]
        elif target_tab_id is None:
            # Pin the active tab once at start so switching tabs mid-turn cannot redirect clicks/polls.
            active = self.call("active_tab")
            if isinstance(active, dict) and active.get("id") is not None:
                target_tab_id = active["id"]

        # Wait for and fill composer first so any navigation has hydrated before capturing reply baseline.
        matched_composer: str | None = None
        last_err: Exception | None = None
        # None = connector attachment not requested; True = attached & chip verified; False = fell back to plain prompt.
        connector_attached: bool | None = None
        connector_label: str | None = None
        normalized_connector = (attach_connector or "").strip().lstrip("@") or None
        fill_deadline = time.monotonic() + (25.0 if url else 12.0)
        while matched_composer is None:
            for selector in composers:
                try:
                    if site_key == "gemini" and normalized_connector:
                        connector_attached, connector_label = self._attach_gemini_connector(
                            tab_id=target_tab_id,
                            composer_selector=selector,
                            prompt=prompt,
                            connector_query=normalized_connector,
                        )
                        matched_composer = selector
                        break
                    else:
                        filled = self.call("page_fill", {"selector": selector, "value": prompt, "tab_id": target_tab_id})
                        if isinstance(filled, dict) and filled.get("filled"):
                            matched_composer = selector
                            break
                        last_err = ExtensionClientError(f"page_fill returned empty result for {selector!r}")
                except ExtensionClientError as error:
                    last_err = error
            if matched_composer is not None or time.monotonic() >= fill_deadline:
                break
            time.sleep(0.8)
        if matched_composer is None:
            raise ExtensionClientError(f"Could not fill composer using selectors {composers}: {last_err}")

        # Capture reply baseline AFTER destination page is hydrated and BEFORE clicking send.
        before_q = self._try_query(assistant_selector, limit=1, include_text=False, tail=True, tab_id=target_tab_id)
        supports_query = before_q is not None
        if supports_query:
            before_count = int(before_q.get("count", 0))
        elif site_key == "chatgpt":
            raw_before = self.call("page_text", {"tab_id": target_tab_id})
            before_count = len(extract_chatgpt_replies_from_text(raw_before if isinstance(raw_before, str) else ""))
        else:
            raw_before_html = self.call("page_html", {"tab_id": target_tab_id})
            before_count = len(extract_assistant_messages(raw_before_html if isinstance(raw_before_html, str) else ""))

        # Brief yield so React/ProseMirror enables the send button after input event.
        time.sleep(0.3)

        sent_via: str | None = None
        for selector in sends:
            try:
                clicked = self.call("page_click", {"selector": selector, "tab_id": target_tab_id})
                if isinstance(clicked, dict) and clicked.get("clicked"):
                    sent_via = f"click:{selector}"
                    break
            except ExtensionClientError:
                continue
        if sent_via is None:
            self.call("page_press", {"key": "Enter", "selector": matched_composer, "tab_id": target_tab_id})
            sent_via = f"press:Enter:{matched_composer}"

        completed = not wait
        reply = ""
        if wait:
            deadline = time.monotonic() + timeout
            last_candidate = ""
            stable_ticks = 0
            while time.monotonic() < deadline:
                time.sleep(interval)
                if site_key == "gemini":
                    try:
                        self.auto_allow_gemini_permissions(tab_id=target_tab_id)
                    except ExtensionClientError:
                        pass
                if supports_query:
                    stop_q = self._try_query(stop_selector, limit=1, include_text=False, tab_id=target_tab_id)
                    streaming = bool(stop_q and int(stop_q.get("count", 0)) > 0)
                    after_q = self._try_query(assistant_selector, limit=5, include_text=True, tail=True, tab_id=target_tab_id)
                    total_count = int(after_q.get("count", 0)) if after_q else 0
                    items = [
                        str(it.get("text") or "").strip()
                        for it in (after_q.get("items", []) if after_q else [])
                        if str(it.get("text") or "").strip()
                    ]
                    if total_count > before_count and items:
                        candidate = items[-1]
                        if not streaming and candidate == last_candidate:
                            if stop_pattern:
                                html = self.call("page_html", {"tab_id": target_tab_id})
                                if isinstance(html, str) and stop_re.search(html):
                                    continue
                            reply = candidate
                            completed = True
                            break
                        last_candidate = candidate
                else:
                    candidate = ""
                    if site_key == "chatgpt":
                        text = self.call("page_text", {"tab_id": target_tab_id})
                        replies = extract_chatgpt_replies_from_text(text if isinstance(text, str) else "")
                        if len(replies) > before_count:
                            candidate = replies[-1]
                    else:
                        html_poll = self.call("page_html", {"tab_id": target_tab_id})
                        msgs = extract_assistant_messages(html_poll if isinstance(html_poll, str) else "")
                        if len(msgs) > before_count:
                            candidate = msgs[-1]
                    if candidate:
                        if candidate == last_candidate:
                            stable_ticks += 1
                            if stable_ticks >= 1:
                                # Confirm generation is not merely paused mid-stream via stop_pattern.
                                html = self.call("page_html", {"tab_id": target_tab_id})
                                if isinstance(html, str) and stop_re.search(html):
                                    stable_ticks = 0
                                    continue
                                reply = candidate
                                completed = True
                                break
                        else:
                            last_candidate = candidate
                            stable_ticks = 0
            if not reply and last_candidate:
                reply = last_candidate

        suggested_follow_ups: list[str] = []
        if site_key == "gemini" and wait:
            sugg_q = self._try_query(
                _GEMINI_FOLLOW_UP_BUTTON_SELECTOR,
                limit=10,
                include_text=True,
                tab_id=target_tab_id,
            )
            if sugg_q and isinstance(sugg_q.get("items"), list):
                suggested_follow_ups = [
                    str(it.get("text") or "").strip()
                    for it in sugg_q["items"]
                    if isinstance(it, dict) and str(it.get("text") or "").strip()
                ]

        meta = self.call("page_title", {"tab_id": target_tab_id})
        result: dict[str, Any] = {
            "tab_id": target_tab_id,
            "url": meta.get("url") if isinstance(meta, dict) else url,
            "title": meta.get("title") if isinstance(meta, dict) else "",
            "composer": matched_composer,
            "sent_via": sent_via,
            "completed": completed,
            "reply": reply,
        }
        if connector_attached is not None:
            result["connector_attached"] = connector_attached
            if connector_label:
                result["connector_label"] = connector_label
        if suggested_follow_ups:
            result["suggested_follow_ups"] = suggested_follow_ups
        return result
