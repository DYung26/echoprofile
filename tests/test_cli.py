from __future__ import annotations

import argparse
import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from echoprofile.cli import cmd_ext


class ExtensionFetchCliTests(unittest.TestCase):
    def test_network_fetch_writes_body_to_private_new_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "provider-response.json"
            args = argparse.Namespace(
                ext_action="network-fetch",
                url="https://chatgpt.com/backend-api/conversations/abc12345",
                stdin=False,
                max_bytes=4096,
                tab_id=None,
                output=str(output),
                device="arch",
                mcp_port=None,
                http_timeout=45.0,
                json=False,
            )
            with patch("echoprofile.cli.load_config", return_value=object()), patch(
                "echoprofile.cli.ExtensionClient"
            ) as client_type, contextlib.redirect_stdout(io.StringIO()):
                client_type.return_value.call.return_value = {
                    "status": 200,
                    "contentType": "application/json",
                    "bytes": 2,
                    "url": args.url,
                    "body": "{}",
                }
                cmd_ext(args)

            self.assertEqual(output.read_text(encoding="utf-8"), "{}")
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            client_type.return_value.call.assert_called_once_with(
                "network_fetch",
                {"url": args.url, "max_bytes": 4096, "tab_id": None},
            )

    def test_network_fetch_does_not_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "existing.json"
            output.write_text("keep", encoding="utf-8")
            args = argparse.Namespace(
                ext_action="network-fetch",
                url="https://chatgpt.com/backend-api/conversations/abc12345",
                stdin=False,
                max_bytes=4096,
                tab_id=None,
                output=str(output),
                device="arch",
                mcp_port=None,
                http_timeout=45.0,
                json=False,
            )
            with patch("echoprofile.cli.load_config", return_value=object()), patch(
                "echoprofile.cli.ExtensionClient"
            ) as client_type, contextlib.redirect_stdout(io.StringIO()):
                client_type.return_value.call.return_value = {
                    "status": 200,
                    "contentType": "application/json",
                    "bytes": 2,
                    "url": args.url,
                    "body": "{}",
                }
                with self.assertRaises(FileExistsError):
                    cmd_ext(args)
            self.assertEqual(output.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
