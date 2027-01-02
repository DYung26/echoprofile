"""Canonical URL normalization and existing-tab matching for EchoProfile."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_HOST_ALIASES: dict[str, str] = {
    "chat.openai.com": "chatgpt.com",
}

_TRANSIENT_QUERY_KEYS = frozenset({
    "pli",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "_gl",
    "ref_src",
    "ref_url",
})

_CHATGPT_CONV_RE = re.compile(r"^(?:/g/[^/]+)?/c/([^/?#]+)")
_CLAUDE_CONV_RE = re.compile(r"^/chat/([^/?#]+)")
_GEMINI_CONV_RE = re.compile(r"^(?:/u/\d+)?/app/([^/?#]+)")
_GEMINI_HOME_RE = re.compile(r"^/u/\d+(?:/app)?$")


def _canonical_host(netloc: str) -> str:
    host = netloc.strip().lower()
    return _HOST_ALIASES.get(host, host)


def is_reusable_url(url: str | None) -> bool:
    """Return True for concrete HTTP(S) URLs eligible for tab reuse."""
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urlsplit(raw)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc.strip())


def extract_conversation_key(url: str | None) -> tuple[str, str] | None:
    """Extract (site, conversation_id) for ChatGPT, Claude, or Gemini URLs."""
    if not is_reusable_url(url):
        return None
    parsed = urlsplit((url or "").strip())
    host = _canonical_host(parsed.netloc)
    path = parsed.path.rstrip("/")

    if host == "chatgpt.com":
        match = _CHATGPT_CONV_RE.match(path)
        if match:
            return ("chatgpt", match.group(1))
    elif host == "claude.ai":
        match = _CLAUDE_CONV_RE.match(path)
        if match:
            return ("claude", match.group(1))
    elif host == "gemini.google.com":
        match = _GEMINI_CONV_RE.match(path)
        if match:
            return ("gemini", match.group(1))
    return None


def blank_home_site(url: str | None) -> str | None:
    """Return site key if url is a blank home/new-chat URL for a supported AI web app."""
    if not is_reusable_url(url):
        return None
    parsed = urlsplit((url or "").strip())
    host = _canonical_host(parsed.netloc)
    path = parsed.path.rstrip("/")

    if host == "chatgpt.com" and path == "":
        return "chatgpt"
    if host == "gemini.google.com" and (path in {"", "/app"} or bool(_GEMINI_HOME_RE.match(path))):
        return "gemini"
    if host == "claude.ai" and path in {"", "/new"}:
        return "claude"
    return None


def normalize_tab_url(url: str | None) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """Normalize a URL into (canonical_host, canonical_path, sorted_meaningful_query)."""
    parsed = urlsplit((url or "").strip())
    host = _canonical_host(parsed.netloc)
    path = parsed.path.rstrip("/")
    query_items: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=False):
        lower_key = key.lower()
        if lower_key in _TRANSIENT_QUERY_KEYS or lower_key.startswith("utm_"):
            continue
        query_items.append((lower_key, value))
    query_items.sort()
    return host, path, tuple(query_items)


def urls_match(candidate_url: str | None, target_url: str | None) -> bool:
    """Return True when candidate_url represents the same logical destination as target_url."""
    if not is_reusable_url(candidate_url) or not is_reusable_url(target_url):
        return False

    cand_conv = extract_conversation_key(candidate_url)
    target_conv = extract_conversation_key(target_url)
    if cand_conv is not None or target_conv is not None:
        return cand_conv is not None and cand_conv == target_conv

    cand_home = blank_home_site(candidate_url)
    target_home = blank_home_site(target_url)
    if cand_home is not None and target_home is not None:
        return cand_home == target_home

    return normalize_tab_url(candidate_url) == normalize_tab_url(target_url)


def find_reusable_tab(
    tabs: list[dict[str, Any]],
    target_url: str | None,
) -> dict[str, Any] | None:
    """Find the best existing tab matching target_url, preferring exact canonical & active tabs."""
    if not is_reusable_url(target_url):
        return None
    target_norm = normalize_tab_url(target_url)
    matches: list[tuple[int, dict[str, Any]]] = []
    for tab in tabs:
        if not isinstance(tab, dict) or tab.get("id") is None:
            continue
        tab_url = str(tab.get("url") or "").strip()
        if not urls_match(tab_url, target_url):
            continue
        cand_norm = normalize_tab_url(tab_url)
        exact_path = (cand_norm[0], cand_norm[1]) == (target_norm[0], target_norm[1])
        score = (3 if exact_path else 2) + (1 if tab.get("active") else 0)
        matches.append((score, tab))
    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]
