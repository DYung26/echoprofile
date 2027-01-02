"""Unit and regression tests for URL normalization and existing-tab reuse."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from echoprofile import mcp_server
from echoprofile.config import Config
from echoprofile.extension_client import ExtensionClient
from echoprofile.tab_urls import (
    blank_home_key,
    blank_home_site,
    extract_conversation_key,
    find_reusable_tab,
    is_reusable_url,
    normalize_tab_url,
    urls_match,
)

_CHATGPT = "https://" + "chatgpt.com"
_CHAT_OPENAI = "https://" + "chat.openai.com"
_GEMINI = "https://" + "gemini.google.com"
_CLAUDE = "https://" + "claude.ai"
_LOCAL = "http://" + "127.0.0.1:8756/health"
_EXAMPLE = "https://" + "example.com"


class TabUrlsTests(unittest.TestCase):
    def test_is_reusable_url(self) -> None:
        self.assertTrue(is_reusable_url(f"{_CHATGPT}/"))
        self.assertTrue(is_reusable_url(_LOCAL))
        self.assertFalse(is_reusable_url("about:blank"))
        self.assertFalse(is_reusable_url("chrome://extensions"))
        self.assertFalse(is_reusable_url(""))
        self.assertFalse(is_reusable_url(None))

    def test_normalize_ignores_transient_query_params_trailing_slash_and_fragment_on_ai_hosts(self) -> None:
        a = f"{_GEMINI}/app/abc123/?pli=1&utm_source=test#top"
        b = f"{_GEMINI}/app/abc123"
        self.assertEqual(normalize_tab_url(a), normalize_tab_url(b))
        self.assertTrue(urls_match(a, b))

    def test_preserves_meaningful_query_params_case_blank_values_and_generic_fragments(self) -> None:
        a = f"{_EXAMPLE}/search?q=one&utm_medium=email"
        b = f"{_EXAMPLE}/search?q=two"
        c = f"{_EXAMPLE}/search/?q=one"
        self.assertFalse(urls_match(a, b))
        self.assertTrue(urls_match(a, c))
        # Case-sensitive query key names and blank query values must stay distinct
        self.assertFalse(urls_match(f"{_EXAMPLE}/search?Q=one", f"{_EXAMPLE}/search?q=one"))
        self.assertFalse(urls_match(f"{_EXAMPLE}/search?preview=", f"{_EXAMPLE}/search"))
        self.assertTrue(urls_match(f"{_EXAMPLE}/search?preview=&utm_source=x", f"{_EXAMPLE}/search?preview="))
        # Hash-based SPA routes must stay distinct
        self.assertFalse(urls_match(f"{_EXAMPLE}/#/records/1", f"{_EXAMPLE}/#/records/2"))
        self.assertTrue(urls_match(f"{_EXAMPLE}/#/records/1", f"{_EXAMPLE}/#/records/1"))
        # Scheme must be preserved for generic URLs (HTTP vs HTTPS are distinct)
        self.assertFalse(urls_match("http://" + "example.com/app", f"{_EXAMPLE}/app"))
        self.assertTrue(urls_match("http://" + "example.com/app/", "http://" + "example.com/app"))
        # Relative order of repeated query parameters must be preserved
        self.assertFalse(
            urls_match(f"{_EXAMPLE}/search?sort=name&sort=date", f"{_EXAMPLE}/search?sort=date&sort=name")
        )
        self.assertTrue(
            urls_match(f"{_EXAMPLE}/search?b=2&sort=name&sort=date", f"{_EXAMPLE}/search?sort=name&sort=date&b=2")
        )

    def test_conversation_id_matching_across_aliases_and_prefixes(self) -> None:
        self.assertEqual(
            extract_conversation_key(f"{_CHAT_OPENAI}/c/6b349833-4f10-83e8-981e-9d9b4a8f7fbd"),
            ("chatgpt", "6b349833-4f10-83e8-981e-9d9b4a8f7fbd"),
        )
        self.assertTrue(
            urls_match(
                f"{_CHATGPT}/g/g-p-123/c/6b349833-4f10-83e8-981e-9d9b4a8f7fbd?model=auto",
                f"{_CHAT_OPENAI}/c/6b349833-4f10-83e8-981e-9d9b4a8f7fbd",
            )
        )
        self.assertTrue(
            urls_match(
                f"{_CLAUDE}/project/proj_123/chat/chat_456",
                f"{_CLAUDE}/chat/chat_456",
            )
        )
        self.assertTrue(
            urls_match(
                f"{_GEMINI}/u/0/app/085070a7a36bc373?pli=1",
                f"{_GEMINI}/app/085070a7a36bc373",
            )
        )
        self.assertFalse(
            urls_match(
                f"{_GEMINI}/app/085070a7a36bc373",
                f"{_GEMINI}/app/9999999999999999",
            )
        )
        self.assertFalse(
            urls_match(
                f"{_GEMINI}/app/085070a7a36bc373",
                f"{_GEMINI}/app",
            )
        )

    def test_blank_home_url_matching_preserves_gemini_account_index(self) -> None:
        self.assertEqual(blank_home_site(f"{_CHATGPT}/"), "chatgpt")
        self.assertEqual(blank_home_site(_CHAT_OPENAI), "chatgpt")
        self.assertEqual(blank_home_key(f"{_GEMINI}/u/0/app?pli=1"), ("gemini", "0"))
        self.assertEqual(blank_home_key(f"{_GEMINI}/u/1/app?pli=1"), ("gemini", "1"))
        self.assertEqual(blank_home_key(f"{_GEMINI}/app"), ("gemini", "0"))
        self.assertEqual(blank_home_site(f"{_CLAUDE}/new"), "claude")
        self.assertIsNone(blank_home_site(f"{_CLAUDE}/chat/123"))

        # Default account /app matches /u/0/app, but NEVER /u/1/app
        self.assertTrue(urls_match(f"{_GEMINI}/u/0/app?pli=1", f"{_GEMINI}/app"))
        self.assertFalse(urls_match(f"{_GEMINI}/u/1/app?pli=1", f"{_GEMINI}/app"))
        self.assertFalse(urls_match(f"{_GEMINI}/u/1/app", f"{_GEMINI}/u/0/app"))
        self.assertTrue(urls_match(f"{_GEMINI}/u/1/app?pli=1", f"{_GEMINI}/u/1/app"))
        self.assertTrue(urls_match(f"{_CLAUDE}/", f"{_CLAUDE}/new"))

    def test_find_reusable_tab_prefers_exact_and_active(self) -> None:
        tabs = [
            {"id": 10, "url": f"{_GEMINI}/u/0/app/abc123", "active": False},
            {"id": 11, "url": f"{_GEMINI}/app/abc123?pli=1", "active": False},
            {"id": 12, "url": f"{_GEMINI}/app/abc123", "active": True},
        ]
        matched = find_reusable_tab(tabs, f"{_GEMINI}/app/abc123")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], 12)


class ExtensionClientTabReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = Config(
            profile_dir=Path("/tmp/echoprofile-test"),
            host="127.0.0.1",
            port=8756,
            default_url="about:blank",
            extension_token="test-token",
        )

    def test_open_or_reuse_tab_reuses_and_activates_matching_tab(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "tabs_list":
                return [
                    {"id": 5, "url": f"{_GEMINI}/app/xyz?pli=1", "active": False},
                ]
            if tool_name == "activate_tab":
                return {"active": payload["tab_id"]}
            raise AssertionError(f"Unexpected call: {tool_name}")

        with patch.object(client, "call", side_effect=fake_call):
            result = client.open_or_reuse_tab(f"{_GEMINI}/app/xyz")

        self.assertEqual(result["id"], 5)
        self.assertTrue(result["reused"])
        self.assertEqual(calls, [("tabs_list", {}), ("activate_tab", {"tab_id": 5})])

    def test_open_or_reuse_tab_respects_background_and_force_new(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "new_tab":
                return {"id": 99, "url": payload["url"]}
            raise AssertionError(f"Unexpected call: {tool_name}")

        with patch.object(client, "call", side_effect=fake_call):
            result = client.open_or_reuse_tab(
                f"{_CHATGPT}/",
                active=False,
                reuse_existing=False,
            )

        self.assertEqual(result["id"], 99)
        self.assertFalse(result["reused"])
        self.assertEqual(
            calls,
            [("new_tab", {"url": f"{_CHATGPT}/", "active": False, "reuse_existing": False})],
        )

    def test_send_prompt_with_new_tab_reuses_existing_tab_when_composer_empty(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "tabs_list":
                return [{"id": 21, "url": f"{_CHATGPT}/c/abc?utm_source=x", "active": False}]
            if tool_name == "activate_tab":
                return {"active": 21}
            if tool_name == "page_fill":
                return {"filled": True}
            if tool_name == "page_click":
                return {"clicked": True}
            if tool_name == "page_title":
                return {"title": "Chat", "url": f"{_CHATGPT}/c/abc"}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.send_prompt(
                "hello",
                url=f"{_CHATGPT}/c/abc",
                new_tab=True,
                wait=False,
            )

        self.assertEqual(result["tab_id"], 21)
        self.assertFalse(any(name == "new_tab" for name, _ in calls))
        self.assertIn(("activate_tab", {"tab_id": 21}), calls)

    def test_send_prompt_opens_fresh_tab_when_reused_tab_has_unsent_draft(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "tabs_list":
                return [{"id": 21, "url": f"{_CHATGPT}/", "active": False}]
            if tool_name == "activate_tab":
                return {"active": payload["tab_id"]}
            if tool_name == "page_query" and payload.get("tab_id") == 21:
                return {"count": 1, "items": [{"tag": "div", "text": "my unsent user draft"}]}
            if tool_name == "new_tab":
                return {"id": 99, "url": payload["url"]}
            if tool_name == "page_fill":
                self.assertEqual(payload["tab_id"], 99)
                return {"filled": True}
            if tool_name == "page_click":
                return {"clicked": True}
            if tool_name == "page_title":
                return {"title": "Chat", "url": f"{_CHATGPT}/"}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.send_prompt(
                "hello",
                url=f"{_CHATGPT}/",
                new_tab=True,
                wait=False,
            )

        self.assertEqual(result["tab_id"], 99)
        self.assertTrue(any(name == "new_tab" and p.get("reuse_existing") is False for name, p in calls))


class McpServerTabReuseTests(unittest.TestCase):
    def test_mcp_new_tab_reuses_matching_tab_by_default(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_api(action: str, payload: dict | None = None):
            calls.append((action, dict(payload or {})))
            if action == "tabs.list":
                return [{"id": 44, "url": f"{_GEMINI}/u/0/app?pli=1", "active": False}]
            if action == "tabs.activate":
                return {"active": 44}
            raise AssertionError(f"Unexpected action: {action}")

        with patch.object(mcp_server, "_call_api", side_effect=fake_api):
            resp = mcp_server.handle({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "new_tab", "arguments": {"url": f"{_GEMINI}/app"}},
            })

        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["id"], 44)
        self.assertTrue(data["reused"])
        self.assertEqual(calls, [("tabs.list", {}), ("tabs.activate", {"tabId": 44})])

    def test_mcp_new_tab_respects_reuse_existing_false(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_api(action: str, payload: dict | None = None):
            calls.append((action, dict(payload or {})))
            if action == "tabs.new":
                return {"id": 55, "url": payload["url"]}
            raise AssertionError(f"Unexpected action: {action}")

        with patch.object(mcp_server, "_call_api", side_effect=fake_api):
            resp = mcp_server.handle({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "new_tab",
                    "arguments": {"url": f"{_GEMINI}/app", "reuse_existing": False},
                },
            })

        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["id"], 55)
        self.assertFalse(data["reused"])
        self.assertEqual(
            calls,
            [("tabs.new", {"url": f"{_GEMINI}/app", "active": True})],
        )


if __name__ == "__main__":
    unittest.main()
