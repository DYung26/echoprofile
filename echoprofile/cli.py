from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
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

        if action == "network-fetch":
            url = _read_text_arg(args.url, use_stdin=args.stdin, label="URL").strip()
            if not url:
                raise ExtensionClientError("Network fetch URL cannot be empty.")
            result = client.call("network_fetch", {"url": url, "max_bytes": args.max_bytes, "tab_id": args.tab_id})
            if not isinstance(result, dict) or not isinstance(result.get("body"), str):
                raise ExtensionClientError("Network fetch returned an invalid response payload.")
            output_path = Path(args.output).expanduser()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(output_path, flags, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output_file:
                    output_file.write(result["body"])
            except Exception:
                try:
                    output_path.unlink()
                except OSError:
                    pass
                raise
            metadata = {key: result.get(key) for key in ("status", "contentType", "bytes", "url")}
            metadata["content_type"] = metadata.pop("contentType")
            _print_json(metadata)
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
            if args.no_attach_connector:
                attach_connector = None
            elif args.attach_connector is not None:
                attach_connector = args.attach_connector.strip().lstrip("@") or None
            else:
                attach_connector = "meta" if args.site == "gemini" else None
            result = client.send_prompt(
                prompt,
                url=args.url,
                tab_id=args.tab_id,
                new_tab=args.new_tab,
                site=args.site,
                composer_selectors=args.composer or None,
                send_selectors=args.send or None,
                stop_pattern=args.stop,
                attach_connector=attach_connector,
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

    p_ext_fetch = ext_sub.add_parser("network-fetch", help="Perform a bounded, read-only HTTPS GET using a matching open page session")
    p_ext_fetch.add_argument("url", nargs="?", default=None, help="Absolute HTTPS URL (or pass --stdin)")
    p_ext_fetch.add_argument("--stdin", action="store_true", help="Read URL from stdin")
    p_ext_fetch.add_argument("--output", required=True, help="Write response body to a new mode-0600 file")
    p_ext_fetch.add_argument("--max-bytes", type=int, default=16777216, help="Maximum response size in bytes (default: 16777216)")
    p_ext_fetch.add_argument("--tab-id", type=int, default=None, help="Require a specific same-origin browser tab")
    p_ext_fetch.set_defaults(func=cmd_ext)

    p_ext_new = ext_sub.add_parser("new-tab", help="Open a new browser tab")
    p_ext_new.add_argument("url", nargs="?", default="about:blank", help="URL to open")
    p_ext_new.add_argument("--background", action="store_true", help="Open tab without focusing it")
    p_ext_new.set_defaults(func=cmd_ext)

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

    p_ext_prompt = ext_sub.add_parser("send-prompt", help="Fill and send a prompt to ChatGPT/Claude/Gemini web and optionally wait for the reply")
    p_ext_prompt.add_argument("prompt", nargs="?", default=None, help="Prompt text (or '-' / --stdin)")
    p_ext_prompt.add_argument("--stdin", action="store_true", help="Read prompt from stdin")
    p_ext_prompt.add_argument("--url", default=None, help="Optional project or conversation URL to open first")
    p_ext_prompt.add_argument("--tab-id", type=int, default=None)
    p_ext_prompt.add_argument("--new-tab", action="store_true", help="Open --url in a new tab instead of navigating")
    p_ext_prompt.add_argument("--site", choices=["chatgpt", "claude", "gemini"], default="chatgpt")
    p_ext_prompt.add_argument("--composer", action="append", default=[], help="Override composer CSS selector (repeatable)")
    p_ext_prompt.add_argument("--send", action="append", default=[], help="Override send-button CSS selector (repeatable)")
    p_ext_prompt.add_argument("--stop", default=None, help="Override stop-streaming HTML regex")
    connector_group = p_ext_prompt.add_mutually_exclusive_group()
    connector_group.add_argument(
        "--attach-connector",
        default=None,
        help="Optional @-mention connector filter to attach on Gemini Web (defaults to 'meta' for --site gemini).",
    )
    connector_group.add_argument(
        "--no-attach-connector",
        action="store_true",
        help="Disable automatic @-mention connector attachment on Gemini Web.",
    )
    p_ext_prompt.add_argument("--no-wait", action="store_true", help="Return immediately after sending without waiting for completion")
    p_ext_prompt.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for completion (default: 180)")
    p_ext_prompt.add_argument("--interval", type=float, default=1.5, help="Polling interval in seconds (default: 1.5)")
    p_ext_prompt.set_defaults(func=cmd_ext)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
