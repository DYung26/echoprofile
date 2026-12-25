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

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_PLAYBOOKS_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "maestro" / "browser-playbooks.json"

_DEFAULT_SITE_SELECTORS: dict[str, dict[str, Any]] = {
    "chatgpt": {
        "composer": [
            "#prompt-textarea",
            "div[contenteditable='true'][id='prompt-textarea']",
            "textarea[data-id='root']",
            "div[role='textbox'][contenteditable='true']",
        ],
        "send": [
            "button[data-testid='send-button']",
            "button[aria-label='Send prompt']",
            "button[aria-label='Send']",
        ],
        "stop_pattern": r'data-testid="stop-button"|aria-label="Stop streaming"',
        "composer_pattern": r'id="prompt-textarea"|data-id="root"|role="textbox"',
    },
    "claude": {
        "composer": [
            "div.ProseMirror[contenteditable='true']",
            "div[contenteditable='true'][aria-label*='Claude']",
            "fieldset div[contenteditable='true']",
        ],
        "send": [
            "button[aria-label='Send message']",
            "button[aria-label='Send Message']",
        ],
        "stop_pattern": r'aria-label="Stop response"|aria-label="Stop Response"',
        "composer_pattern": r'ProseMirror|aria-label="[^"]*Claude',
    },
}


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


class _AssistantMessageExtractor(HTMLParser):
    """Extract text content of elements with data-message-author-role='assistant'."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []
        self._depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth > 0:
            self._depth += 1
            if tag.lower() in {"p", "br", "li", "div", "pre", "h1", "h2", "h3", "h4"}:
                self._parts.append("\n")
            return
        attr_map = dict(attrs)
        if attr_map.get("data-message-author-role") == "assistant":
            self._depth = 1
            self._parts = []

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
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "page_query",
            {
                "selector": selector,
                "attrs": attrs or [],
                "limit": limit,
                "include_text": include_text,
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
        tab_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Use fast in-page page.query when supported, returning None if remote extension is older."""
        try:
            result = self.query(selector, attrs=attrs, limit=limit, include_text=include_text, tab_id=tab_id)
            return result if isinstance(result, dict) and "count" in result else None
        except ExtensionClientError:
            return None

    def links(self, *, tab_id: int | None = None, pattern: str | None = None) -> list[dict[str, str]]:
        queried = self._try_query("a[href]", attrs=["href"], limit=500, include_text=True, tab_id=tab_id)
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

    def send_prompt(
        self,
        prompt: str,
        *,
        url: str | None = None,
        tab_id: int | None = None,
        new_tab: bool = False,
        site: str = "chatgpt",
        composer_selectors: list[str] | None = None,
        send_selectors: list[str] | None = None,
        stop_pattern: str | None = None,
        wait: bool = True,
        timeout: float = 180.0,
        interval: float = 1.5,
    ) -> dict[str, Any]:
        site_cfg = load_site_selectors(site)
        composers = composer_selectors or site_cfg["composer"]
        sends = send_selectors or site_cfg["send"]
        stop_re = stop_pattern or site_cfg["stop_pattern"]
        composer_re = site_cfg.get("composer_pattern", r'id="prompt-textarea"|contenteditable="true"')
        stop_selector = (
            "button[data-testid='stop-button'], button[aria-label='Stop streaming'], "
            "button[aria-label='Stop response'], button[aria-label='Stop Response']"
        )
        composer_css = ", ".join(composers)

        target_tab_id = tab_id
        if url:
            if new_tab:
                created = self.call("new_tab", {"url": url, "active": True})
                target_tab_id = created.get("id") if isinstance(created, dict) else target_tab_id
            else:
                nav = self.call("navigate", {"url": url, "tab_id": target_tab_id})
                if isinstance(nav, dict) and nav.get("tabId") is not None:
                    target_tab_id = nav["tabId"]
            self.wait_for_selector(
                composer_css,
                present=True,
                tab_id=target_tab_id,
                timeout=30.0,
                interval=0.5,
                fallback_html_pattern=composer_re,
            )

        before_q = self._try_query("[data-message-author-role='assistant']", limit=200, include_text=False, tab_id=target_tab_id)
        if before_q is not None:
            before_count = int(before_q.get("count", 0))
        else:
            before_html = self.call("page_html", {"tab_id": target_tab_id})
            before_messages = extract_assistant_messages(before_html) if isinstance(before_html, str) else []
            before_count = len(before_messages)

        matched_composer: str | None = None
        last_err: Exception | None = None
        for selector in composers:
            try:
                self.call("page_fill", {"selector": selector, "value": prompt, "tab_id": target_tab_id})
                matched_composer = selector
                break
            except ExtensionClientError as error:
                last_err = error
        if matched_composer is None:
            raise ExtensionClientError(f"Could not fill composer using selectors {composers}: {last_err}")

        # Brief yield so React/ProseMirror enables the send button after input event.
        time.sleep(0.3)

        sent_via: str | None = None
        for selector in sends:
            try:
                self.call("page_click", {"selector": selector, "tab_id": target_tab_id})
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
            # Wait briefly for streaming indicator to appear (up to 15s), then wait for it to finish.
            saw_stop = self.wait_for_selector(
                stop_selector,
                present=True,
                tab_id=target_tab_id,
                timeout=15.0,
                interval=0.5,
                fallback_html_pattern=stop_re,
            )
            if saw_stop:
                completed = self.wait_for_selector(
                    stop_selector,
                    present=False,
                    tab_id=target_tab_id,
                    timeout=timeout,
                    interval=interval,
                    fallback_html_pattern=stop_re,
                )
            # Small settle pause for final DOM commit.
            time.sleep(0.5)
            after_q = self._try_query("[data-message-author-role='assistant']", limit=200, include_text=True, tab_id=target_tab_id)
            if after_q is not None:
                items = [str(it.get("text") or "").strip() for it in after_q.get("items", []) if str(it.get("text") or "").strip()]
                if len(items) > before_count:
                    reply = items[-1]
                    completed = True
                elif saw_stop and items:
                    reply = items[-1]
            else:
                after_html = self.call("page_html", {"tab_id": target_tab_id})
                if isinstance(after_html, str):
                    after_messages = extract_assistant_messages(after_html)
                    if len(after_messages) > before_count:
                        reply = after_messages[-1]
                        completed = True
                    elif saw_stop and after_messages:
                        reply = after_messages[-1]
            if not reply and not saw_stop:
                completed = False

        meta = self.call("page_title", {"tab_id": target_tab_id})
        return {
            "tab_id": target_tab_id,
            "url": meta.get("url") if isinstance(meta, dict) else url,
            "title": meta.get("title") if isinstance(meta, dict) else "",
            "composer": matched_composer,
            "sent_via": sent_via,
            "completed": completed,
            "reply": reply,
        }
