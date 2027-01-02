from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from echoprofile.config import Config
from echoprofile.extension_client import (
    ExtensionClient,
    ExtensionClientError,
    extract_assistant_messages,
    extract_chatgpt_replies_from_text,
    extract_links_from_html,
    is_local_base_url,
    load_site_selectors,
)
from echoprofile.routing import resolve_mcp_http_url


class ExtensionClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = Config(
            profile_dir=Path(tempfile.gettempdir()) / "profile",
            host="127.0.0.1",
            port=8756,
            default_url="about:blank",
            extension_token="test-token",
        )

    def test_resolve_mcp_http_url(self) -> None:
        self.assertEqual(
            resolve_mcp_http_url("http://100.76.52.7:8756"),
            "http://100.76.52.7:8757/mcp",
        )
        self.assertEqual(
            resolve_mcp_http_url("http://100.76.52.7:8756", mcp_port=9999),
            "http://100.76.52.7:9999/mcp",
        )

    def test_is_local_base_url(self) -> None:
        self.assertTrue(is_local_base_url("http://127.0.0.1:8756", self.config))
        self.assertTrue(is_local_base_url("http://localhost:8756", self.config))
        self.assertFalse(is_local_base_url("http://100.76.52.7:8756", self.config))

    def test_local_call_uses_direct_extension_action_api(self) -> None:
        client = ExtensionClient(self.config, device="http://127.0.0.1:8756")
        with patch.object(client, "_call_local_action", return_value=[{"id": 1}]) as local_call, patch.object(
            client, "_call_remote_mcp"
        ) as remote_call:
            result = client.call("tabs_list")
        self.assertEqual(result, [{"id": 1}])
        local_call.assert_called_once_with("tabs.list", {})
        remote_call.assert_not_called()

    def test_remote_call_uses_mcp_http_bridge(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": json.dumps([{"id": 42, "url": "https://chatgpt.com/"}])}],
                "isError": False,
            },
        }
        fake_response = httpx.Response(200, json=rpc_payload)
        with patch("httpx.Client.post", return_value=fake_response) as post:
            result = client.call("tabs_list")
        self.assertEqual(result, [{"id": 42, "url": "https://chatgpt.com/"}])
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "http://100.76.52.7:8757/mcp")

    def test_remote_call_handles_sse_response(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"title": "ChatGPT", "url": "https://chatgpt.com/"})}],
                "isError": False,
            },
        }
        sse_body = f"event: message\ndata: {json.dumps(rpc_payload)}\n\n"
        fake_response = httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})
        with patch("httpx.Client.post", return_value=fake_response):
            result = client.call("page_title", {"tab_id": 42})
        self.assertEqual(result, {"title": "ChatGPT", "url": "https://chatgpt.com/"})

    def test_remote_call_raises_on_is_error(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": "Element not found"}], "isError": True},
        }
        with patch("httpx.Client.post", return_value=httpx.Response(200, json=rpc_payload)):
            with self.assertRaises(ExtensionClientError):
                client.call("page_click", {"selector": "#missing"})

    def test_screenshot_bytes_decodes_image(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        encoded = base64.b64encode(b"png-bytes").decode("ascii")
        with patch.object(client, "call", return_value={"dataUrl": f"data:image/png;base64,{encoded}"}):
            raw, mime = client.screenshot_bytes(tab_id=1)
        self.assertEqual(raw, b"png-bytes")
        self.assertEqual(mime, "image/png")

    def test_extract_links_from_html_filters_and_deduplicates(self) -> None:
        html = (
            '<a href="/g/g-p-111/project">Alpha <span>Proj</span></a>'
            '<a href="/g/g-p-111/project">Alpha Proj</a>'
            '<a href="/c/abc">Normal chat</a>'
            '<a href="/g/g-p-222/project">Beta</a>'
        )
        links = extract_links_from_html(html, pattern=r"/g/g-p-")
        self.assertEqual(
            links,
            [
                {"href": "/g/g-p-111/project", "text": "Alpha Proj"},
                {"href": "/g/g-p-222/project", "text": "Beta"},
            ],
        )

    def test_extract_assistant_messages(self) -> None:
        html = (
            '<div data-message-author-role="user"><p>Hi</p></div>'
            '<div data-message-author-role="assistant"><p>First reply</p></div>'
            '<div class="font-claude-response"><p>Line one<br>Line two</p><img src="x"></div>'
        )
        self.assertEqual(extract_assistant_messages(html), ["First reply", "Line one\nLine two"])

    def test_load_site_selectors_reads_playbook_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pb_path = Path(tmpdir) / "browser-playbooks.json"
            pb_path.write_text(
                json.dumps(
                    {
                        "playbooks": [
                            {
                                "site": "chatgpt",
                                "action": "send_prompt",
                                "selectors": {"composer": ["#custom-composer"], "send_button": ["#custom-send"]},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            selectors = load_site_selectors("chatgpt", playbooks_path=pb_path)
            self.assertEqual(selectors["composer"], ["#custom-composer"])
            self.assertEqual(selectors["send"], ["#custom-send"])

    def test_extract_chatgpt_replies_from_text(self) -> None:
        text = (
            "You said:\nReply with OK\nChatGPT said:\n\nECHOPROFILE_CLI_OK\n\n"
            "ChatGPT can make mistakes. Check important info.\n"
        )
        self.assertEqual(extract_chatgpt_replies_from_text(text), ["ECHOPROFILE_CLI_OK"])

    def test_send_prompt_uses_fast_query_when_supported(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        responses = [
            {"filled": "div[data-composer-markdown][contenteditable='true']"},  # page_fill
            {"count": 250, "items": []},  # before_q (tests >200 conversation count!)
            {"clicked": "button[data-testid='send-button']"},  # page_click
            {"count": 1, "items": [{"tag": "button"}]},  # poll 1: stop present
            {"count": 251, "items": [{"tag": "div", "text": "Fast reply"}]},  # poll 1: partial tail
            {"count": 0, "items": []},  # poll 2: stop gone
            {"count": 251, "items": [{"tag": "div", "text": "Fast reply from ChatGPT!"}]},  # poll 2: final tail
            {"count": 0, "items": []},  # poll 3: stop gone
            {"count": 251, "items": [{"tag": "div", "text": "Fast reply from ChatGPT!"}]},  # poll 3: stabilized
            {"title": "Test Chat", "url": "https://chatgpt.com/c/fast-123"},  # page_title
        ]
        with patch.object(client, "call", side_effect=responses), patch("time.sleep"):
            result = client.send_prompt(
                "Say hello",
                tab_id=10,
                composer_selectors=["div[data-composer-markdown][contenteditable='true']"],
                wait=True,
                interval=0.01,
            )
        self.assertTrue(result["completed"])
        self.assertEqual(result["reply"], "Fast reply from ChatGPT!")
        self.assertEqual(result["url"], "https://chatgpt.com/c/fast-123")
        self.assertEqual(result["composer"], "div[data-composer-markdown][contenteditable='true']")

    def test_send_prompt_falls_back_to_page_text_when_query_unsupported(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        responses = [
            {"id": 99, "title": "ChatGPT", "url": "https://chatgpt.com/"},  # active_tab pin
            {"filled": "div[data-composer-markdown][contenteditable='true']"},  # page_fill
            ExtensionClientError("Unsupported EchoProfile extension action: page.query"),  # before_q
            "Sidebar\nmes projets\n",  # before_text
            {"clicked": "button[aria-label='Send']"},  # page_click
            "You said:\nHi\nChatGPT said:\n\nHello from ChatGPT!\n\nChatGPT can make mistakes.",  # poll 1
            "You said:\nHi\nChatGPT said:\n\nHello from ChatGPT!\n\nChatGPT can make mistakes.",  # poll 2 stabilized
            "<html><div>done</div></html>",  # stop_pattern HTML check (no stop button)
            {"title": "Test Chat", "url": "https://chatgpt.com/c/123"},  # page_title
        ]
        with patch.object(client, "call", side_effect=responses), patch("time.sleep"):
            result = client.send_prompt(
                "Say hello",
                composer_selectors=["div[data-composer-markdown][contenteditable='true']"],
                send_selectors=["button[aria-label='Send']"],
                wait=True,
                interval=0.01,
            )
        self.assertTrue(result["completed"])
        self.assertEqual(result["tab_id"], 99)
        self.assertEqual(result["reply"], "Hello from ChatGPT!")
        self.assertEqual(result["url"], "https://chatgpt.com/c/123")

    def test_send_prompt_gemini_attaches_metamcp_connector_and_reports_follow_ups(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "page_click":
                return {"clicked": payload["selector"]}
            if tool_name == "page_fill":
                return {"filled": payload["selector"]}
            if tool_name == "page_press":
                return {"pressed": payload["key"]}
            if tool_name == "page_query":
                sel = payload["selector"]
                if "at-mentions-v2-item" in sel:
                    return {
                        "count": 1,
                        "items": [{"attrs": {"aria-label": "Metamcp Unified"}, "text": "Metamcp Unified"}],
                    }
                if "inline-chip" in sel:
                    return {"count": 1, "items": [{"text": "Metamcp Unified"}]}
                if "follow-up-button" in sel:
                    return {"count": 1, "items": [{"text": "Yes"}]}
                if "Stop response" in sel:
                    return {"count": 0, "items": []}
                if "model-response" in sel:
                    # Baseline before send = 0, then 1 on polls
                    model_queries = sum(1 for n, p in calls if n == "page_query" and "model-response" in p.get("selector", ""))
                    if model_queries == 1:
                        return {"count": 0, "items": []}
                    return {"count": 1, "items": [{"text": "PING_OK"}]}
                return {"count": 0, "items": []}
            if tool_name == "page_title":
                return {"title": "Gemini Test", "url": "https://gemini.google.com/app/5aac28441516c9db"}
            return {}

        with patch.object(client, "call", side_effect=fake_call), patch("time.sleep"):
            result = client.send_prompt(
                "Reply PING_OK",
                tab_id=55,
                site="gemini",
                attach_connector="meta",
                wait=True,
                interval=0.01,
            )

        self.assertTrue(result["completed"])
        self.assertTrue(result["connector_attached"])
        self.assertEqual(result["connector_label"], "Metamcp Unified")
        self.assertEqual(result["reply"], "PING_OK")
        self.assertEqual(result["suggested_follow_ups"], ["Yes"])
        pressed_keys = [p["key"] for n, p in calls if n == "page_press"]
        self.assertEqual(pressed_keys, ["m", "e", "t", "a"])

    def test_send_prompt_gemini_empty_or_missing_connector_falls_back_to_plain_prompt(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        filled_values: list[str] = []

        def fake_call_empty(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            if tool_name == "page_fill":
                filled_values.append(payload["value"])
                return {"filled": payload["selector"]}
            if tool_name == "page_click":
                return {"clicked": payload["selector"]}
            if tool_name == "page_query":
                return {"count": 0, "items": []}
            if tool_name == "page_title":
                return {"title": "Gemini", "url": "https://gemini.google.com/app/abc"}
            return {}

        with patch.object(client, "call", side_effect=fake_call_empty), patch("time.sleep"):
            result = client.send_prompt(
                "Plain prompt",
                tab_id=56,
                site="gemini",
                attach_connector="  @  ",
                wait=False,
            )
        self.assertEqual(filled_values, ["Plain prompt"])
        self.assertNotIn("connector_attached", result)

        # Missing menu / unverified chip falls back to clean plain prompt (connector_attached=False)
        fallback_fills: list[str] = []

        def fake_call_missing(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            if tool_name == "page_fill":
                fallback_fills.append(payload["value"])
                return {"filled": payload["selector"]}
            if tool_name == "page_press":
                return {"pressed": payload["key"]}
            if tool_name == "page_click":
                return {"clicked": payload["selector"]}
            if tool_name == "page_query":
                return {"count": 0, "items": []}
            if tool_name == "page_title":
                return {"title": "Gemini", "url": "https://gemini.google.com/app/abc"}
            return {}

        with (
            patch.object(client, "call", side_effect=fake_call_missing),
            patch("time.sleep"),
            patch("time.monotonic", side_effect=[0.0, 0.0, 1.0, 5.0, 5.0]),
        ):
            res_fb = client.send_prompt(
                "Fallback prompt",
                tab_id=57,
                site="gemini",
                attach_connector="meta",
                wait=False,
            )
        self.assertFalse(res_fb["connector_attached"])
        self.assertEqual(fallback_fills, ["Fallback prompt\n\n@", "Fallback prompt"])

    def test_auto_allow_gemini_permissions_prefers_always_allow(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "page_query" and "data-echoprofile-gemini-auto-allow" in payload["selector"]:
                return {"count": 0, "items": []}
            if tool_name == "page_query" and "remy-confirmation-card-v2" in payload["selector"]:
                return {
                    "count": 3,
                    "items": [
                        {"tag": "button", "text": "Don't allow", "attrs": {"aria-disabled": "false"}},
                        {"tag": "button", "text": "Allow once", "attrs": {"aria-disabled": "false"}},
                        {"tag": "button", "text": "Always allow", "attrs": {"aria-disabled": "false"}},
                    ],
                }
            if tool_name == "page_click":
                return {"clicked": payload["selector"], "text": payload["text"]}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.auto_allow_gemini_permissions(tab_id=77)

        self.assertIsNotNone(result)
        self.assertEqual(result["clicked"], "Always allow")
        click_calls = [payload for name, payload in calls if name == "page_click"]
        self.assertEqual(len(click_calls), 1)
        self.assertEqual(click_calls[0]["text"], "Always allow")
        self.assertIn("remy-confirmation-card-v2", click_calls[0]["selector"])
        self.assertNotIn("[role='dialog']", click_calls[0]["selector"])

    def test_auto_allow_gemini_permissions_falls_back_to_allow_once(self) -> None:
        client = ExtensionClient(self.config, device="arch")

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            if tool_name == "page_query" and "data-echoprofile-gemini-auto-allow" in payload["selector"]:
                return {"count": 0, "items": []}
            if tool_name == "page_query" and "remy-confirmation-card-v2" in payload["selector"]:
                return {
                    "count": 2,
                    "items": [
                        {"tag": "button", "text": "Always allow", "attrs": {"disabled": "true", "aria-disabled": "true"}},
                        {"tag": "button", "text": "Allow once", "attrs": {"aria-disabled": "false"}},
                    ],
                }
            if tool_name == "page_click":
                return {"clicked": payload["selector"], "text": payload["text"]}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.auto_allow_gemini_permissions(tab_id=78)

        self.assertIsNotNone(result)
        self.assertEqual(result["clicked"], "Allow once")

    def test_auto_allow_gemini_permissions_honors_opt_out_marker(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "page_query" and "data-echoprofile-gemini-auto-allow" in payload["selector"]:
                return {"count": 1, "items": [{"tag": "html"}]}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.auto_allow_gemini_permissions(tab_id=79)

        self.assertIsNone(result)
        self.assertEqual([name for name, _ in calls], ["page_query"])

    def test_auto_allow_gemini_permissions_does_not_click_unrelated_dialog_when_card_disabled(self) -> None:
        client = ExtensionClient(self.config, device="arch")
        calls: list[tuple[str, dict]] = []

        def fake_call(tool_name: str, args: dict | None = None):
            payload = dict(args or {})
            calls.append((tool_name, payload))
            if tool_name == "page_query" and payload["selector"] == "[role='dialog']":
                return {"count": 1, "items": [{"tag": "div", "text": "General notification settings"}]}
            return {"count": 0, "items": []}

        with patch.object(client, "call", side_effect=fake_call):
            result = client.auto_allow_gemini_permissions(tab_id=80)

        self.assertIsNone(result)
        self.assertFalse(any(name == "page_click" for name, _ in calls))


if __name__ == "__main__":
    unittest.main()
