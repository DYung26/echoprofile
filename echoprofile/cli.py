from __future__ import annotations

import argparse
import json
import os
import re
import stat
import time
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from datetime import datetime, timezone
import sys

import httpx

from echoprofile.config import EXTENSION_TOKEN_FILE, MAESTRO_PROFILE_DIR, load_config
from echoprofile.extension_client import ExtensionClient, ExtensionClientError
from echoprofile.routing import DEVICE_URLS, device_status, resolve_base_url, save_device, selected_device


def _connection_error(config, base_url: str | None = None) -> None:
    endpoint = base_url or config.base_url
    print(f"Could not reach echoprofile server at {endpoint}.")
    print("Start it first with: echoprofile serve")
    sys.exit(1)


def _fail_on_error(response: httpx.Response, action: str) -> None:
    """Print the server's actual error detail and exit, instead of letting
    raise_for_status() surface a bare, undiagnosable 500 traceback.
    """
    if response.status_code < 400:
        return
    try:
        detail = response.json().get("detail", response.text)
    except Exception:
        detail = response.text
    print(f"{action} failed ({response.status_code}): {detail}")
    sys.exit(1)


def cmd_login(args: argparse.Namespace) -> None:
    """Ask the running `serve` process to open the persistent Edge profile,
    headed, and keep it open. Log in by hand directly in that window - it
    stays open across as many `clone` calls as you want; each one reads its
    current state fresh. Close it later with `echoprofile logout`.
    """
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    load_switchboard = not args.no_switchboard and config.switchboard_extension_dir is not None and (config.switchboard_extension_dir / "manifest.json").is_file()
    load_multica = config.multica_extension_dir is not None and (config.multica_extension_dir / "manifest.json").is_file()
    if not args.no_switchboard and not load_switchboard:
        print(f"Optional Switchboard extension unavailable; skipping: {config.switchboard_extension_dir}")
    if config.multica_extension_dir is not None and not load_multica:
        print(f"Optional Multica extension unavailable; skipping: {config.multica_extension_dir}")
    load_chatgpt = args.chatgpt_extension
    extension_dirs = [Path(path).expanduser() for path in args.extension]
    print("Asking the server to open the persistent profile - this can take ")
    print("a while on a first/cold launch. Watch for a new browser window.")
    try:
        response = httpx.post(
            f"{base_url}/persistent/open",
            json={
                "load_switchboard": load_switchboard,
                "load_multica": load_multica,
                "load_chatgpt": load_chatgpt,
                "load_echoprofile": True,
                "extension_dirs": [str(path) for path in extension_dirs],
                "restrict_extensions": args.restrict_extensions,
            },
            timeout=120.0,
        )
    except httpx.ReadTimeout:
        print(
            "No response from the server after 120s. Check the `serve` "
            "terminal/log - if a browser window did open, it's still open "
            "and usable even though this command gave up waiting; run "
            "`echoprofile persistent-status` to confirm once it settles."
        )
        sys.exit(1)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    if response.status_code == 409:
        print("Persistent profile is already open.")
        return
    _fail_on_error(response, "Opening persistent profile")
    print(f"Persistent profile open at {config.profile_dir}")
    if load_switchboard:
        print("Switchboard extension loaded.")
    if load_multica:
        print("Multica Web Runtime extension loaded.")
    print("EchoProfile Browser Control extension loaded.")
    if load_chatgpt:
        print("ChatGPT extension requested.")
    for extension_dir in extension_dirs:
        print(f"Custom extension requested: {extension_dir}")
    print("Log in as needed in that window. It stays open until `echoprofile logout`.")


def cmd_extension_token(args: argparse.Namespace) -> None:
    """Print the local browser-extension pairing token."""
    config = load_config()
    print(config.extension_token)
    print(f"Token file: {EXTENSION_TOKEN_FILE}", file=sys.stderr)


def cmd_logout(args: argparse.Namespace) -> None:
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    try:
        response = httpx.post(f"{base_url}/persistent/close", timeout=30.0)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    if response.status_code == 409:
        print("Persistent profile is not open.")
        return
    _fail_on_error(response, "Closing persistent profile")
    print("Persistent profile closed.")


def cmd_persistent_status(args: argparse.Namespace) -> None:
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    try:
        response = httpx.get(f"{base_url}/persistent", timeout=10.0)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    _fail_on_error(response, "Checking persistent status")
    is_open = response.json()["open"]
    print("open" if is_open else "closed")


def cmd_seed_from_maestro(args: argparse.Namespace) -> None:
    """One-time filesystem copy of Maestro's persistent profile into this
    tool's own profile dir. A plain shutil.copytree, not a Playwright
    launch - never opens either profile, so it can't contend for a
    SingletonLock on Maestro's side or this tool's side.
    """
    config = load_config()
    source = MAESTRO_PROFILE_DIR
    if not source.exists():
        print(f"No Maestro profile found at {source}")
        sys.exit(1)

    lock_file = source / "SingletonLock"
    if lock_file.exists() and not args.force:
        print(f"Maestro's profile at {source} looks like it's currently open (SingletonLock present).")
        print("Close Maestro's browser session first, or re-run with --force to copy anyway.")
        sys.exit(1)

    if config.profile_dir.exists():
        if not args.force:
            print(f"{config.profile_dir} already exists. Re-run with --force to overwrite it.")
            sys.exit(1)
        shutil.rmtree(config.profile_dir)

    print(f"Copying {source} -> {config.profile_dir} ...")
    shutil.copytree(source, config.profile_dir, symlinks=True, ignore=shutil.ignore_patterns("SingletonLock", "SingletonCookie", "SingletonSocket"))
    print("Done. echoprofile now has its own independent copy of the login state.")


def cmd_serve(_args: argparse.Namespace) -> None:
    from echoprofile.server import run

    run()


def cmd_clone(args: argparse.Namespace) -> None:
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    try:
        response = httpx.post(f"{base_url}/clone", json={"url": args.url}, timeout=60.0)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    _fail_on_error(response, "Clone")
    clone = response.json()
    print(f"Spun up clone {clone['id']} -> {clone['url']}")


def cmd_list(args: argparse.Namespace) -> None:
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    try:
        response = httpx.get(f"{base_url}/clones", timeout=10.0)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    _fail_on_error(response, "Listing clones")
    clones = response.json()
    if not clones:
        print("No active clones.")
        return
    for c in clones:
        print(f"{c['id']}  {c['created_at']}  {c['url']}")


def cmd_close(args: argparse.Namespace) -> None:
    config = load_config()
    base_url = resolve_base_url(config, getattr(args, 'device', None))
    try:
        response = httpx.post(f"{base_url}/clones/{args.clone_id}/close", timeout=10.0)
    except httpx.RequestError:
        _connection_error(config, base_url)
        return
    if response.status_code == 404:
        print(f"No clone with id {args.clone_id!r}.")
        sys.exit(1)
    _fail_on_error(response, "Closing clone")
    print(f"Closed clone {args.clone_id}")



def cmd_device(args: argparse.Namespace) -> None:
    if args.device_action == "use":
        try:
            save_device(args.name)
        except ValueError as error:
            print(error)
            sys.exit(2)
        print(f"Device selection set to: {args.name.lower()}")
        return

    choice = selected_device()
    print(f"Selected: {choice}")
    for name, url, healthy in device_status():
        marker = " (selected)" if choice == name else ""
        status = "healthy" if healthy else "offline"
        print(f"{name:8} {status:7} {url}{marker}")



def cmd_setup_browser(args: argparse.Namespace) -> None:
    """Install the browser build paired with this pinned Playwright release."""
    config = load_config()
    browser = args.browser or ("msedge" if config.channel == "msedge" else "chromium")
    if browser not in {"chromium", "msedge"}:
        print(f"Unsupported browser target: {browser}")
        sys.exit(2)
    print(f"Installing {browser} for the installed Playwright version...")
    result = subprocess.run([sys.executable, "-m", "playwright", "install", browser], check=False)
    if result.returncode:
        sys.exit(result.returncode)
    from importlib.metadata import version
    print(f"{browser} is installed and paired with Playwright {version('playwright')}." )


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _read_text_arg(value: str | None, *, use_stdin: bool, label: str) -> str:
    if use_stdin or value == "-":
        return sys.stdin.read()
    if value is None:
        print(f"Missing {label}. Provide it as an argument or pass --stdin.")
        sys.exit(2)
    return value


def _normalize_identity_prompt(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(normalized.split())


def _history_search_query(prompt: str) -> str:
    tokens = list(re.finditer(r"[A-Za-z0-9][A-Za-z0-9._-]{6,}", prompt))
    if tokens:
        anchor = max(tokens, key=lambda match: (len(match.group(0)), -match.start()))
        start = max(0, anchor.start() - 60)
    else:
        start = max(0, (len(prompt) - 120) // 2)
    return prompt[start : start + 120].strip()


def _chatgpt_conversation_id(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.hostname not in {"chatgpt.com", "chat.openai.com"}:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    try:
        marker = parts.index("c")
    except ValueError:
        return None
    if marker + 1 >= len(parts):
        return None
    conversation_id = parts[marker + 1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", conversation_id):
        return None
    return conversation_id, parsed.netloc


def _chatgpt_user_messages(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    mapping = payload.get("mapping")
    if isinstance(mapping, dict):
        records = [node.get("message") for node in mapping.values() if isinstance(node, dict)]
    elif isinstance(payload.get("messages"), list):
        records = payload["messages"]
    else:
        records = []
    messages: list[str] = []
    for message in records:
        if not isinstance(message, dict) or (message.get("author") or {}).get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, dict):
            parts = content.get("parts")
            if isinstance(parts, list):
                chunks: list[str] = []
                for part in parts:
                    if isinstance(part, str):
                        chunks.append(part)
                    elif isinstance(part, dict):
                        value = part.get("text")
                        if isinstance(value, str):
                            chunks.append(value)
                text = "".join(chunks)
            else:
                text = content.get("text", "") if isinstance(content.get("text"), str) else ""
        else:
            text = ""
        if text.strip():
            messages.append(text)
    return messages


def _find_chatgpt_conversation(client: ExtensionClient, prompt: str, max_candidates: int = 25) -> dict[str, object]:
    expected = _normalize_identity_prompt(prompt)
    if not expected or len(expected) > 200_000:
        return {"matched": False, "reason": "invalid_prompt", "match_count": 0}
    max_candidates = max(1, min(int(max_candidates), 50))
    active = None
    tab_id = None
    skipped = 0
    truncated = False
    matches: dict[str, dict[str, object]] = {}

    try:
        try:
            active = client.call("active_tab")
        except Exception:
            active = None
        tab = client.call("new_tab", {"url": "https://chatgpt.com", "active": False})
        tab_id = tab.get("id") if isinstance(tab, dict) else None
        if not isinstance(tab_id, int):
            return {"matched": False, "reason": "browser_tab_unavailable", "match_count": 0}
        try:
            client.call("activate_tab", {"tab_id": tab_id})
        except Exception:
            # Search interaction requires focus; fail closed if the owned tab cannot be activated.
            return {"matched": False, "reason": "browser_tab_unavailable", "match_count": 0}
        try:
            client.wait_for_selector(
                'button[aria-label="Search"]',
                tab_id=tab_id,
                timeout=25,
                interval=0.5,
                fallback_html_pattern=r'aria-label="Search"',
            )
        except Exception:
            return {"matched": False, "reason": "conversation_history_unavailable", "match_count": 0}

        def collect_links() -> list[dict[str, str]]:
            raw = client.links(tab_id=tab_id, pattern=r"/c/")
            if not isinstance(raw, list):
                return []
            results: list[dict[str, str]] = []
            seen_sessions: set[str] = set()
            for item in raw:
                if not isinstance(item, dict) or not isinstance(item.get("href"), str):
                    continue
                href = urljoin("https://chatgpt.com", item["href"])
                identity = _chatgpt_conversation_id(href)
                if identity is None or identity[0] in seen_sessions:
                    continue
                seen_sessions.add(identity[0])
                results.append({"url": href, "provider_session_id": identity[0], "title": str(item.get("text") or "")})
            return results

        candidates = collect_links()

        def inspect_candidates(items: list[dict[str, str]]) -> None:
            nonlocal skipped, truncated
            unseen: list[dict[str, str]] = []
            seen_in_batch: set[str] = set()
            for item in items:
                session_id = item["provider_session_id"]
                if session_id in inspected_ids or session_id in seen_in_batch:
                    continue
                seen_in_batch.add(session_id)
                unseen.append(item)
            remaining = max_candidates - len(inspected_ids)
            if remaining <= 0:
                truncated = truncated or bool(unseen)
                return
            if len(unseen) > remaining:
                truncated = True
            for item in unseen[:remaining]:
                session_id = item["provider_session_id"]
                inspected_ids.add(session_id)
                host = urlsplit(item["url"]).netloc
                api_url = f"https://{host}/backend-api/conversation/{session_id}"
                try:
                    response = client.call(
                        "provider_api_fetch",
                        {"url": api_url, "tab_id": tab_id, "max_bytes": 16777216},
                    )
                    if not isinstance(response, dict) or response.get("status") != 200:
                        skipped += 1
                        continue
                    if "json" not in str(response.get("contentType") or "").lower():
                        skipped += 1
                        continue
                    body = response.get("body")
                    if not isinstance(body, str):
                        skipped += 1
                        continue
                    payload = json.loads(body)
                    response_id = payload.get("conversation_id") or payload.get("id")
                    if response_id and str(response_id) != session_id:
                        skipped += 1
                        continue
                    user_messages = _chatgpt_user_messages(payload)
                    matching_indexes = [
                        index for index, message in enumerate(user_messages)
                        if _normalize_identity_prompt(message) == expected
                    ]
                    if matching_indexes:
                        matches[session_id] = {
                            "title": item["title"] or str(payload.get("title") or ""),
                            "conversation_url": item["url"],
                            "provider_session_id": session_id,
                            "matched_message_indexes": matching_indexes,
                        }
                except Exception:
                    skipped += 1

        inspected_ids: set[str] = set()
        # Reserve budget for provider search; recent sidebar links are only a fast first pass.
        recent_limit = min(10, max_candidates)
        if max_candidates <= 10 and len(candidates) > recent_limit:
            truncated = True
        inspect_candidates(candidates[:recent_limit])
        if len(inspected_ids) < max_candidates:
            query = _history_search_query(expected)
            try:
                client.call("page_click", {"selector": 'button[aria-label="Search"]', "tab_id": tab_id})
                client.call("page_fill", {"selector": 'input[aria-label="Search"]', "value": query, "tab_id": tab_id})
                client.call("page_press", {"key": "Enter", "selector": 'input[aria-label="Search"]', "tab_id": tab_id})
                time.sleep(1.5)
                searched = collect_links()
                inspect_candidates(searched)
            except Exception:
                skipped += 1
        else:
            truncated = True

        if len(matches) > 1:
            return {"matched": False, "reason": "ambiguous_candidates", "match_count": len(matches)}
        if skipped or truncated:
            return {
                "matched": False,
                "reason": "provider_history_incomplete",
                "match_count": len(matches),
                "skipped_candidates": skipped,
                "truncated": truncated,
            }
        if len(matches) == 1:
            item = next(iter(matches.values()))
            return {
                "matched": True,
                "reason": "matched",
                "provider": "chatgpt",
                "provider_session_id": item["provider_session_id"],
                "conversation_url": item["conversation_url"],
                "title": item["title"],
                "matched_message_indexes": item["matched_message_indexes"],
                "discovery_method": "exact_prompt_match",
                "normalization_version": "line_endings_whitespace_case_sensitive_v1",
                "match_score": 1.0,
                "match_count": 1,
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }
        return {"matched": False, "reason": "no_exact_match", "match_count": 0, "scanned_candidates": len(inspected_ids)}
    except Exception:
        return {"matched": False, "reason": "provider_history_unavailable", "match_count": 0}
    finally:
        if isinstance(tab_id, int):
            try:
                client.call("close_tab", {"tab_id": tab_id})
            except Exception:
                pass
        if isinstance(active, dict) and isinstance(active.get("id"), int):
            try:
                client.call("activate_tab", {"tab_id": active["id"]})
            except Exception:
                pass


def cmd_ext(args: argparse.Namespace) -> None:
    config = load_config()
    try:
        client = ExtensionClient(
            config,
            device=getattr(args, "device", None),
            mcp_port=getattr(args, "mcp_port", None),
            timeout=getattr(args, "http_timeout", 45.0),
        )
        action = args.ext_action
        as_json = getattr(args, "json", False)

        if action == "fetch":
            url = _read_text_arg(args.url, use_stdin=args.stdin, label="provider API URL").strip()
            result = client.call(
                "provider_api_fetch",
                {"url": url, "tab_id": args.tab_id, "max_bytes": args.max_bytes},
            )
            if not isinstance(result, dict) or not isinstance(result.get("body"), str):
                raise ExtensionClientError("Provider API fetch returned an invalid response")
            output = Path(args.output).expanduser()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(output, flags, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(result["body"])
            except Exception:
                output.unlink(missing_ok=True)
                raise
            metadata = {
                "status": result.get("status"),
                "content_type": result.get("contentType"),
                "bytes": result.get("bytes"),
                "output": str(output),
            }
            _print_json(metadata) if as_json else print(
                f"HTTP {metadata['status']} {metadata['content_type']} ({metadata['bytes']} bytes)"
            )
            return

        if action == "find-conversation":
            prompt_path = Path(args.prompt_file).expanduser()
            if prompt_path.is_symlink():
                raise ExtensionClientError("Prompt file must not be a symlink")
            mode = stat.S_IMODE(prompt_path.stat().st_mode)
            if mode & 0o077:
                raise ExtensionClientError("Prompt file must be private (0600 or stricter)")
            prompt = prompt_path.read_text(encoding="utf-8")
            if args.provider != "chatgpt":
                _print_json({"matched": False, "reason": "unsupported_provider", "match_count": 0})
                return
            result = _find_chatgpt_conversation(client, prompt, args.max_candidates)
            _print_json(result) if as_json else print(
                f"Matched {result.get('conversation_url')}" if result.get("matched") else str(result.get("reason"))
            )
            return

        if action == "status":
            result = client.status()
            if as_json:
                _print_json(result)
            else:
                connected = result.get("connected") if isinstance(result, dict) else False
                print("connected" if connected else "disconnected")
            return

        if action == "tabs":
            tabs = client.call("tabs_list")
            if as_json:
                _print_json(tabs)
            else:
                for tab in tabs or []:
                    marker = "*" if tab.get("active") else " "
                    print(f"{marker} {tab.get('id')}  {tab.get('title') or ''}  {tab.get('url') or ''}")
            return

        if action == "active-tab":
            tab = client.call("active_tab")
            if as_json:
                _print_json(tab)
            else:
                print(f"{tab.get('id')}  {tab.get('title') or ''}  {tab.get('url') or ''}")
            return

        if action == "new-tab":
            result = client.call("new_tab", {"url": args.url, "active": not args.background})
            _print_json(result) if as_json else print(f"{result.get('id')}  {result.get('url') or ''}")
            return

        if action == "close-tab":
            result = client.call("close_tab", {"tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Closed tab {result.get('closed', args.tab_id)}")
            return

        if action == "activate-tab":
            result = client.call("activate_tab", {"tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Activated tab {result.get('active', args.tab_id)}")
            return

        if action == "navigate":
            result = client.call("navigate", {"url": args.url, "tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"{result.get('tabId')}  {result.get('url')}")
            return

        if action == "title":
            result = client.call("page_title", {"tab_id": args.tab_id})
            if as_json:
                _print_json(result)
            else:
                print(f"{result.get('title') or ''}\n{result.get('url') or ''}")
            return

        if action == "text":
            result = client.call("page_text", {"tab_id": args.tab_id})
            _print_json({"text": result}) if as_json else print(result if isinstance(result, str) else "")
            return

        if action == "html":
            result = client.call("page_html", {"tab_id": args.tab_id})
            _print_json({"html": result}) if as_json else print(result if isinstance(result, str) else "")
            return

        if action == "click":
            result = client.call("page_click", {"selector": args.selector, "text": args.text, "tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Clicked {args.selector}" + (f" ({args.text})" if args.text else ""))
            return

        if action == "query":
            result = client.query(
                args.selector,
                attrs=args.attr or [],
                limit=args.limit,
                include_text=not args.no_text,
                tab_id=args.tab_id,
            )
            if as_json:
                _print_json(result)
            else:
                print(f"Matched {result.get('count', 0)} element(s):")
                for item in result.get("items", []):
                    attrs_str = " ".join(f"{k}={v}" for k, v in (item.get("attrs") or {}).items())
                    text_str = " ".join(str(item.get("text") or "").split())[:120]
                    print(f"  <{item.get('tag', '?')}> {attrs_str} {text_str}".rstrip())
            return

        if action == "fill":
            value = _read_text_arg(args.value, use_stdin=args.stdin, label="value")
            result = client.call("page_fill", {"selector": args.selector, "value": value, "tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Filled {args.selector}")
            return

        if action == "press":
            result = client.call("page_press", {"key": args.key, "selector": args.selector, "tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Pressed {args.key}")
            return

        if action == "scroll":
            result = client.call("page_scroll", {"x": args.x, "y": args.y, "tab_id": args.tab_id})
            _print_json(result) if as_json else print(f"Scrolled to ({result.get('x')}, {result.get('y')})")
            return

        if action == "screenshot":
            if args.output:
                raw, mime = client.screenshot_bytes(tab_id=args.tab_id, fmt=args.format, full_page=args.full_page)
                out_path = Path(args.output).expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(raw)
                payload = {"saved": str(out_path), "bytes": len(raw), "mimeType": mime}
                _print_json(payload) if as_json else print(f"Saved screenshot ({len(raw)} bytes) -> {out_path}")
            else:
                result = client.call("page_screenshot", {"tab_id": args.tab_id, "format": args.format, "full_page": args.full_page})
                _print_json(result)
            return

        if action == "links":
            links = client.links(tab_id=args.tab_id, pattern=args.match)
            if as_json:
                _print_json(links)
            else:
                for item in links:
                    print(f"{item['href']}\t{item['text']}")
            return

        if action == "wait-for":
            ok = client.wait_for_html(
                args.pattern,
                present=not args.gone,
                tab_id=args.tab_id,
                timeout=args.timeout,
                interval=args.interval,
            )
            if as_json:
                _print_json({"matched": ok, "pattern": args.pattern, "gone": args.gone})
            elif ok:
                print("ok")
            else:
                print(f"Timed out waiting for pattern: {args.pattern}", file=sys.stderr)
            if not ok:
                sys.exit(1)
            return

        if action == "send-prompt":
            prompt = _read_text_arg(args.prompt, use_stdin=args.stdin, label="prompt")
            result = client.send_prompt(
                prompt,
                url=args.url,
                tab_id=args.tab_id,
                new_tab=args.new_tab,
                site=args.site,
                composer_selectors=args.composer or None,
                send_selectors=args.send or None,
                stop_pattern=args.stop,
                wait=not args.no_wait,
                timeout=args.timeout,
                interval=args.interval,
            )
            if as_json:
                _print_json(result)
            else:
                print(f"URL: {result.get('url') or ''}")
                if result.get("reply"):
                    print(result["reply"])
            if not result.get("completed", True):
                sys.exit(1)
            return

    except (ExtensionClientError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)



def main() -> None:
    parser = argparse.ArgumentParser(prog="echoprofile")
    parser.add_argument(
        "--device", help="Target arch, omarchy, laptop, vps, an explicit base URL, or auto for this command"
    )
    subparsers = parser.add_subparsers(required=True)

    p_setup = subparsers.add_parser(
        "setup-browser",
        help="Install the browser binary paired with the pinned Playwright version",
    )
    p_setup.add_argument("--browser", choices=["chromium", "msedge"], help="Override the configured browser")
    p_setup.set_defaults(func=cmd_setup_browser)

    p_device = subparsers.add_parser("device", help="Select a browser device or inspect device health")
    device_actions = p_device.add_subparsers(dest="device_action", required=True)
    p_device_use = device_actions.add_parser("use", help="Persist the target device: auto, arch, omarchy, laptop, or vps")
    p_device_use.add_argument("name", choices=["auto", *DEVICE_URLS])
    p_device_use.set_defaults(func=cmd_device)
    p_device_status = device_actions.add_parser("status", help="Show health for each known device")
    p_device_status.set_defaults(func=cmd_device)

    p_login = subparsers.add_parser(
        "login", help="Open the persistent Edge profile (via `serve`) and keep it open for reuse"
    )
    p_login.add_argument(
        "--chatgpt-extension",
        action="store_true",
        help="Load the ChatGPT unpacked extension configured by ECHOPROFILE_CHATGPT_EXTENSION_DIR",
    )
    p_login.add_argument(
        "--extension",
        action="append",
        default=[],
        metavar="DIR",
        help="Load an additional unpacked extension directory (repeatable)",
    )
    p_login.add_argument(
        "--restrict-extensions",
        action="store_true",
        help="Disable extensions except those explicitly selected for this launch",
    )
    p_login.add_argument(
        "--no-switchboard",
        action="store_true",
        help="Skip loading the Switchboard extension (Multica Web Runtime remains enabled)",
    )
    p_login.set_defaults(func=cmd_login)

    p_token = subparsers.add_parser("extension-token", help="Print the local browser-extension pairing token")
    p_token.set_defaults(func=cmd_extension_token)

    p_logout = subparsers.add_parser("logout", help="Close the open persistent Edge profile")
    p_logout.set_defaults(func=cmd_logout)

    p_persistent_status = subparsers.add_parser("persistent-status", help="Show whether the persistent profile is open")
    p_persistent_status.set_defaults(func=cmd_persistent_status)

    p_seed = subparsers.add_parser(
        "seed-from-maestro", help="One-time copy of Maestro's persistent profile into echoprofile's own profile dir"
    )
    p_seed.add_argument("--force", action="store_true", help="Overwrite an existing profile dir / ignore Maestro's SingletonLock check")
    p_seed.set_defaults(func=cmd_seed_from_maestro)

    p_serve = subparsers.add_parser("serve", help="Start the background clone server")
    p_serve.set_defaults(func=cmd_serve)

    p_clone = subparsers.add_parser("clone", help="Spin up a new ephemeral clone")
    p_clone.add_argument("url", nargs="?", default=None, help="URL to open (default: configured default_url)")
    p_clone.set_defaults(func=cmd_clone)

    p_list = subparsers.add_parser("list", help="List active clones")
    p_list.set_defaults(func=cmd_list)

    p_close = subparsers.add_parser("close", help="Close an active clone")
    p_close.add_argument("clone_id")
    p_close.set_defaults(func=cmd_close)

    p_ext = subparsers.add_parser(
        "ext",
        help="Control browser tabs and pages via the EchoProfile browser extension (CLI replacement for extension MCP)",
    )
    p_ext.add_argument("--json", action="store_true", help="Emit structured JSON output")
    p_ext.add_argument("--mcp-port", type=int, default=None, help="Override remote extension HTTP bridge port (default: 8757)")
    p_ext.add_argument("--http-timeout", type=float, default=45.0, help="HTTP request timeout in seconds (default: 45)")
    ext_sub = p_ext.add_subparsers(dest="ext_action", required=True)

    ext_sub.add_parser("status", help="Check whether the EchoProfile browser extension is connected").set_defaults(func=cmd_ext)
    ext_sub.add_parser("tabs", help="List tabs in the extension-controlled browser").set_defaults(func=cmd_ext)
    ext_sub.add_parser("active-tab", help="Show the active tab").set_defaults(func=cmd_ext)

    p_ext_new = ext_sub.add_parser("new-tab", help="Open a new browser tab")
    p_ext_new.add_argument("url", nargs="?", default="about:blank", help="URL to open")
    p_ext_new.add_argument("--background", action="store_true", help="Open tab without focusing it")
    p_ext_new.set_defaults(func=cmd_ext)

    p_ext_fetch = ext_sub.add_parser(
        "fetch",
        help="Fetch a read-only supported-provider API response to a private file (internal automation)",
    )
    p_ext_fetch.add_argument("--url", default=None, help="Provider API URL (or pass --stdin)")
    p_ext_fetch.add_argument("--stdin", action="store_true", help="Read the URL from stdin")
    p_ext_fetch.add_argument("--tab-id", type=int, default=None, help="Use a task-owned provider tab; otherwise create and close a background tab")
    p_ext_fetch.add_argument("--output", required=True, help="New private file path for the response body (mode 0600)")
    p_ext_fetch.add_argument("--max-bytes", type=int, default=12582912, help="Maximum response size (default: 12 MiB; hard cap: 16 MiB)")
    p_ext_fetch.set_defaults(func=cmd_ext)

    p_ext_find = ext_sub.add_parser(
        "find-conversation",
        help="Find a ChatGPT conversation by exact normalized user-prompt match using provider history",
    )
    p_ext_find.add_argument("--provider", choices=["chatgpt"], default="chatgpt")
    p_ext_find.add_argument("--prompt-file", required=True, help="Private file containing the raw task prompt (mode 0600)")
    p_ext_find.add_argument("--max-candidates", type=int, default=25, help="Maximum provider conversations to inspect (1-50)")
    p_ext_find.set_defaults(func=cmd_ext)

    p_ext_close = ext_sub.add_parser("close-tab", help="Close a browser tab by ID")
    p_ext_close.add_argument("tab_id", type=int)
    p_ext_close.set_defaults(func=cmd_ext)

    p_ext_act = ext_sub.add_parser("activate-tab", help="Activate and focus a browser tab by ID")
    p_ext_act.add_argument("tab_id", type=int)
    p_ext_act.set_defaults(func=cmd_ext)

    p_ext_nav = ext_sub.add_parser("navigate", help="Navigate a tab (or active tab) to a URL")
    p_ext_nav.add_argument("url")
    p_ext_nav.add_argument("--tab-id", type=int, default=None)
    p_ext_nav.set_defaults(func=cmd_ext)

    for sub_name, help_text in [
        ("title", "Read title and URL of a tab"),
        ("text", "Read visible text of a tab"),
        ("html", "Read full HTML of a tab"),
    ]:
        p_sub = ext_sub.add_parser(sub_name, help=help_text)
        p_sub.add_argument("--tab-id", type=int, default=None)
        p_sub.set_defaults(func=cmd_ext)

    p_ext_click = ext_sub.add_parser("click", help="Click the first element matching a CSS selector")
    p_ext_click.add_argument("selector")
    p_ext_click.add_argument("--text", default=None, help="Match element containing this visible text")
    p_ext_click.add_argument("--tab-id", type=int, default=None)
    p_ext_click.set_defaults(func=cmd_ext)

    p_ext_query = ext_sub.add_parser("query", help="Query elements by CSS selector in-page (compact, fast)")
    p_ext_query.add_argument("selector")
    p_ext_query.add_argument("--attr", action="append", default=[], help="Attribute name to include (repeatable)")
    p_ext_query.add_argument("--limit", type=int, default=50, help="Max elements to return (default: 50)")
    p_ext_query.add_argument("--no-text", action="store_true", help="Omit element text content")
    p_ext_query.add_argument("--tab-id", type=int, default=None)
    p_ext_query.set_defaults(func=cmd_ext)

    p_ext_fill = ext_sub.add_parser("fill", help="Fill an input, textarea, or contenteditable element")
    p_ext_fill.add_argument("selector")
    p_ext_fill.add_argument("value", nargs="?", default=None, help="Value to enter (or '-' / --stdin)")
    p_ext_fill.add_argument("--stdin", action="store_true", help="Read value from stdin")
    p_ext_fill.add_argument("--tab-id", type=int, default=None)
    p_ext_fill.set_defaults(func=cmd_ext)

    p_ext_press = ext_sub.add_parser("press", help="Press a keyboard key")
    p_ext_press.add_argument("key")
    p_ext_press.add_argument("--selector", default=None, help="Optional CSS selector to focus first")
    p_ext_press.add_argument("--tab-id", type=int, default=None)
    p_ext_press.set_defaults(func=cmd_ext)

    p_ext_scroll = ext_sub.add_parser("scroll", help="Scroll a tab by pixel offsets")
    p_ext_scroll.add_argument("--x", type=int, default=0)
    p_ext_scroll.add_argument("--y", type=int, default=0)
    p_ext_scroll.add_argument("--tab-id", type=int, default=None)
    p_ext_scroll.set_defaults(func=cmd_ext)

    p_ext_shot = ext_sub.add_parser("screenshot", help="Capture a screenshot of a tab")
    p_ext_shot.add_argument("--output", "-o", default=None, help="Write decoded image bytes to this path")
    p_ext_shot.add_argument("--format", choices=["png", "jpeg"], default="png")
    p_ext_shot.add_argument("--full-page", action="store_true")
    p_ext_shot.add_argument("--tab-id", type=int, default=None)
    p_ext_shot.set_defaults(func=cmd_ext)

    p_ext_links = ext_sub.add_parser("links", help="Extract deduplicated <a> links from a tab")
    p_ext_links.add_argument("--match", default=None, help="Regex filter on href or link text")
    p_ext_links.add_argument("--tab-id", type=int, default=None)
    p_ext_links.set_defaults(func=cmd_ext)

    p_ext_wait = ext_sub.add_parser("wait-for", help="Wait until a regex pattern appears (or disappears with --gone) in page HTML")
    p_ext_wait.add_argument("pattern")
    p_ext_wait.add_argument("--gone", action="store_true", help="Wait for pattern to disappear instead of appear")
    p_ext_wait.add_argument("--tab-id", type=int, default=None)
    p_ext_wait.add_argument("--timeout", type=float, default=120.0)
    p_ext_wait.add_argument("--interval", type=float, default=1.0)
    p_ext_wait.set_defaults(func=cmd_ext)

    p_ext_prompt = ext_sub.add_parser("send-prompt", help="Fill and send a prompt to ChatGPT/Claude web and optionally wait for the reply")
    p_ext_prompt.add_argument("prompt", nargs="?", default=None, help="Prompt text (or '-' / --stdin)")
    p_ext_prompt.add_argument("--stdin", action="store_true", help="Read prompt from stdin")
    p_ext_prompt.add_argument("--url", default=None, help="Optional project or conversation URL to open first")
    p_ext_prompt.add_argument("--tab-id", type=int, default=None)
    p_ext_prompt.add_argument("--new-tab", action="store_true", help="Open --url in a new tab instead of navigating")
    p_ext_prompt.add_argument("--site", choices=["chatgpt", "claude"], default="chatgpt")
    p_ext_prompt.add_argument("--composer", action="append", default=[], help="Override composer CSS selector (repeatable)")
    p_ext_prompt.add_argument("--send", action="append", default=[], help="Override send-button CSS selector (repeatable)")
    p_ext_prompt.add_argument("--stop", default=None, help="Override stop-streaming HTML regex")
    p_ext_prompt.add_argument("--no-wait", action="store_true", help="Return immediately after sending without waiting for completion")
    p_ext_prompt.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for completion (default: 180)")
    p_ext_prompt.add_argument("--interval", type=float, default=1.5, help="Polling interval in seconds (default: 1.5)")
    p_ext_prompt.set_defaults(func=cmd_ext)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
