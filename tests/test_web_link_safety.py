#!/usr/bin/env python3
from pathlib import Path
import json
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ExternalLinkSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "web/index.html").read_text()

    def test_dynamic_external_links_use_one_scheme_allowlist(self):
        self.assertIn("function safeExternalUrl", self.html)
        self.assertIn("function externalLink", self.html)
        for unsafe_renderer in [
            'href="${esc(url)}"',
            'href="${esc(item.url)}"',
            'href="${esc(r.source_url)}"',
        ]:
            self.assertNotIn(unsafe_renderer, self.html)

    def test_allowlist_rejects_script_and_data_schemes(self):
        function_source = next(line for line in self.html.splitlines() if line.startswith("function safeExternalUrl"))
        script = function_source + "\nconsole.log(JSON.stringify([" + ",".join([
            "safeExternalUrl('https://example.com/a')",
            "safeExternalUrl('http://example.com/a')",
            "safeExternalUrl('javascript:alert(1)')",
            "safeExternalUrl('data:text/html,x')",
            "safeExternalUrl('file:///etc/passwd')",
            "safeExternalUrl('//example.com/a')",
            "safeExternalUrl(' java\\nscript:alert(1)')",
        ]) + "]))"
        result = subprocess.run(["node", "-e", script], check=True, text=True, capture_output=True)
        values = json.loads(result.stdout)
        self.assertEqual(values[:2], ["https://example.com/a", "http://example.com/a"])
        self.assertEqual(values[2:], ["", "", "", "", ""])


if __name__ == "__main__":
    unittest.main(verbosity=2)
