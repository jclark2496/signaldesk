#!/usr/bin/env python3
"""Static contracts for the read-only SignalDesk Operator Brief UI."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "web" / "index.html"


class OperatorBriefUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = HTML.read_text()

    def test_version_and_accessible_dialog_are_present(self):
        self.assertIn('const UI_VERSION = "1.51-operator-brief-read-only";', self.text)
        self.assertIn('id="operatorBriefBtn"', self.text)
        self.assertIn('aria-controls="operatorBriefDialog"', self.text)
        self.assertIn('id="operatorBriefDialog"', self.text)
        self.assertIn('aria-labelledby="operatorBriefTitle"', self.text)
        self.assertIn('id="closeOperatorBriefBtn"', self.text)

    def test_brief_loads_only_from_read_only_sidecar(self):
        match = re.search(
            r"async function loadOperatorBrief\(\)\{(?P<body>.*?)\n\}\n\nconst VALID_ROSTER_RECOMMENDATIONS",
            self.text,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group("body")
        self.assertIn("fetch('./operator_brief.json',{cache:'no-cache'})", body)
        self.assertNotIn("method:", body)
        self.assertNotRegex(body, r"fetch\([^)]*api/")

    def test_publication_validator_enforces_schema_and_numeric_evidence(self):
        self.assertIn("VALID_OPERATOR_CATEGORIES", self.text)
        self.assertIn("value?.source!=='signaldesk-operator'", self.text)
        self.assertIn("value.context_id!==brief?.context_id", self.text)
        self.assertIn("typeof fact?.source_reference==='string'", self.text)
        self.assertIn("Number.isFinite(fact.value)", self.text)

    def test_current_older_and_unavailable_states_are_explicit(self):
        for marker in (
            "Current operator read",
            "Previous operator read",
            "Operator brief unavailable",
            "Current feed",
            "Older feed",
        ):
            self.assertIn(marker, self.text)

    def test_dialog_has_no_mutation_control(self):
        dialog = re.search(
            r'<dialog class="rosterReviewDialog operatorBriefDialog".*?</dialog>',
            self.text,
            re.DOTALL,
        )
        self.assertIsNotNone(dialog)
        fragment = dialog.group(0)
        self.assertEqual(fragment.count("<button"), 1)
        self.assertIn(">Close</button>", fragment)
        self.assertNotRegex(fragment, r"(?i)>\s*(trade|buy|sell|publish|refresh|apply|change|approve)\b")
        self.assertIn("Read-only interpretation", fragment)

    def test_rendered_copy_states_authority_boundary(self):
        self.assertIn("Explanation only.", self.text)
        self.assertIn("cannot trade, refresh data, publish changes, or alter the roster", self.text)

    def test_mobile_and_reduced_motion_styles_exist(self):
        self.assertIn("@media(max-width:760px){.operatorBriefDialog{width:100%}", self.text)
        self.assertIn("@media(prefers-reduced-motion:reduce){.operatorBriefDialog[open]{animation:none}}", self.text)


if __name__ == "__main__":
    unittest.main()
