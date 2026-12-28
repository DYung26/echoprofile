from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is required for browser-extension tests")
class ProviderApiFetchTests(unittest.TestCase):
    def test_provider_api_fetch_streaming_and_temporary_tab_cleanup(self) -> None:
        test_file = Path(__file__).with_suffix(".js")
        subprocess.run(["node", "--test", str(test_file)], check=True, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
