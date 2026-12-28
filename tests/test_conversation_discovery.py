from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from echoprofile import cli
from echoprofile.cli import _chatgpt_user_messages, _find_chatgpt_conversation, _normalize_identity_prompt


class FakeClient:
    def __init__(self, links: list[dict[str, str]], payloads: dict[str, dict], search_links: list[dict[str, str]] | None = None):
        self.recent_links = links
        self.search_links = search_links if search_links is not None else links
        self.payloads = payloads
        self.calls: list[tuple[str, dict]] = []
        self.link_calls = 0
        self.search_started = False

    @staticmethod
    def assert_provider_api_path(url: str) -> None:
        if "/backend-api/conversation/" not in url:
            raise AssertionError(f"Unexpected ChatGPT API path: {url}")

    def call(self, name: str, arguments: dict | None = None):
        arguments = arguments or {}
        self.calls.append((name, arguments))
        if name == "active_tab":
            return {"id": 101, "url": "https://chatgpt.com/"}
        if name == "new_tab":
            return {"id": 202, "url": arguments["url"]}
        if name == "provider_api_fetch":
            self.assert_provider_api_path(arguments["url"])
            session_id = arguments["url"].rsplit("/", 1)[-1]
            payload = self.payloads[session_id]
            body = json.dumps(payload)
            return {"status": 200, "contentType": "application/json", "body": body, "bytes": len(body)}
        if name == "page_press":
            self.search_started = True
            return {"ok": True}
        if name in {"activate_tab", "close_tab", "page_click", "page_fill"}:
            return {"ok": True}
        raise AssertionError(f"Unexpected client action: {name}")

    def wait_for_selector(self, selector: str, **kwargs):
        self.calls.append(("wait_for_selector", {"selector": selector, **kwargs}))
        return True

    def links(self, *, tab_id: int | None = None, pattern: str | None = None):
        self.link_calls += 1
        return self.search_links if self.search_started else self.recent_links


def _payload(session_id: str, user_messages: list[str]) -> dict:
    mapping = {}
    for index, text in enumerate(user_messages):
        mapping[f"node-{index}"] = {
            "message": {
                "author": {"role": "user"},
                "content": {"content_type": "text", "parts": [text]},
            }
        }
    return {"conversation_id": session_id, "title": "Provider title", "mapping": mapping}


class ConversationDiscoveryTests(unittest.TestCase):
    def test_prompt_normalization_is_whitespace_only_and_case_sensitive(self) -> None:
        self.assertEqual(_normalize_identity_prompt("line one\r\n  line two\tline three"), "line one line two line three")
        self.assertNotEqual(_normalize_identity_prompt("Fix the bug"), _normalize_identity_prompt("fix the bug"))

    def test_extracts_only_chatgpt_user_messages(self) -> None:
        payload = _payload("conversation-123", ["Exact user prompt"])
        payload["mapping"]["assistant"] = {
            "message": {"author": {"role": "assistant"}, "content": {"parts": ["Exact user prompt"]}}
        }
        self.assertEqual(_chatgpt_user_messages(payload), ["Exact user prompt"])

    def test_finds_exact_prompt_from_recent_provider_history_and_restores_tab(self) -> None:
        prompt = "Find this exact task prompt.\nPreserve punctuation!"
        session_id = "conversation-123"
        link = {"href": f"/g/g-p-test/c/{session_id}", "text": "Expected conversation"}
        client = FakeClient([link], {session_id: _payload(session_id, ["Earlier", prompt])})

        result = _find_chatgpt_conversation(client, prompt)

        self.assertTrue(result["matched"], result)
        self.assertEqual(result["provider_session_id"], session_id)
        self.assertEqual(result["conversation_url"], f"https://chatgpt.com/g/g-p-test/c/{session_id}")
        self.assertEqual(result["title"], "Expected conversation")
        self.assertEqual(result["matched_message_indexes"], [1])
        self.assertEqual(result["match_score"], 1.0)
        self.assertNotIn("body", result)
        self.assertIn(("close_tab", {"tab_id": 202}), client.calls)
        self.assertIn(("activate_tab", {"tab_id": 101}), client.calls)

    def test_searches_history_when_recent_links_do_not_match(self) -> None:
        prompt = "Find this exact task prompt."
        session_id = "conversation-456"
        link = {"href": f"/c/{session_id}", "text": "Older conversation"}
        client = FakeClient([], {session_id: _payload(session_id, [prompt])}, [link])

        result = _find_chatgpt_conversation(client, prompt)

        self.assertTrue(result["matched"], result)
        self.assertEqual(result["provider_session_id"], session_id)
        names = [name for name, _ in client.calls]
        self.assertIn("page_click", names)
        self.assertIn("page_fill", names)
        self.assertIn("page_press", names)

    def test_fails_closed_when_any_provider_candidate_could_not_be_checked(self) -> None:
        prompt = "Exact prompt with one unreadable candidate"
        matching_id = "conversation-111"
        unreadable_id = "conversation-222"
        links = [
            {"href": f"/c/{matching_id}", "text": "Exact match"},
            {"href": f"/c/{unreadable_id}", "text": "Unreadable candidate"},
        ]
        client = FakeClient(links, {matching_id: _payload(matching_id, [prompt])})
        result = _find_chatgpt_conversation(client, prompt)
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "provider_history_incomplete")
        self.assertEqual(result["match_count"], 1)

    def test_duplicate_project_and_direct_links_do_not_consume_candidate_budget(self) -> None:
        prompt = "Exact prompt in one conversation"
        session_id = "conversation-555"
        links = [
            {"href": f"/g/g-p-test/c/{session_id}", "text": "Project link"},
            {"href": f"/c/{session_id}", "text": "Direct link"},
        ]
        client = FakeClient(links, {session_id: _payload(session_id, [prompt])})
        result = _find_chatgpt_conversation(client, prompt, max_candidates=2)
        self.assertTrue(result["matched"], result)

    def test_fails_closed_when_candidate_search_is_truncated(self) -> None:
        prompt = "Exact prompt in truncated history"
        session_id = "conversation-333"
        link = {"href": f"/c/{session_id}", "text": "Exact match"}
        client = FakeClient([link, {"href": "/c/conversation-444", "text": "Not inspected"}], {session_id: _payload(session_id, [prompt])})
        result = _find_chatgpt_conversation(client, prompt, max_candidates=1)
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "provider_history_incomplete")
        self.assertTrue(result["truncated"])

    def test_fails_closed_for_ambiguous_exact_matches(self) -> None:
        prompt = "Same exact prompt"
        links = [
            {"href": "/c/conversation-111", "text": "A"},
            {"href": "/c/conversation-222", "text": "B"},
        ]
        payloads = {
            "conversation-111": _payload("conversation-111", [prompt]),
            "conversation-222": _payload("conversation-222", [prompt]),
        }
        result = _find_chatgpt_conversation(FakeClient(links, payloads), prompt)
        self.assertEqual(result["reason"], "ambiguous_candidates")
        self.assertEqual(result["match_count"], 2)

    def test_cli_reads_private_prompt_file_and_does_not_print_prompt(self) -> None:
        prompt = "Private task prompt must not appear in output"
        session_id = "conversation-789"
        link = {"href": f"/c/{session_id}", "text": "Private conversation"}
        fake_client = FakeClient([link], {session_id: _payload(session_id, [prompt])})
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt_file = Path(tmpdir) / "prompt.txt"
            prompt_file.write_text(prompt, encoding="utf-8")
            prompt_file.chmod(0o600)
            args = argparse.Namespace(
                ext_action="find-conversation",
                prompt_file=str(prompt_file),
                provider="chatgpt",
                max_candidates=25,
                json=True,
                device="arch",
                mcp_port=None,
                http_timeout=45.0,
            )
            stdout = io.StringIO()
            with patch.object(cli, "load_config", return_value=object()), patch.object(
                cli, "ExtensionClient", return_value=fake_client
            ), contextlib.redirect_stdout(stdout):
                cli.cmd_ext(args)
            self.assertNotIn(prompt, stdout.getvalue())
            self.assertIn(session_id, stdout.getvalue())
            self.assertEqual(stat.S_IMODE(prompt_file.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
