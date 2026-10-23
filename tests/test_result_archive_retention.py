"""Refresh history stays in the ledgers and current files.

Timestamped full copies of outcomes, snapshots, and pattern stats were written
on every refresh and never read back. These tests lock that in: a refresh still
appends the jsonl ledgers and overwrites the current files, and it does not
leave another dated JSON dump beside them.
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.live_script_import_seam import install

install()
TARGET_MODEL_VERSION = "observed_resistance_v2"
TIMESTAMPED_COPY = re.compile(r"_\d{8}T\d{6}Z\.json$")


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def timestamped_copies(directory: Path) -> list[str]:
    return sorted(
        path.name
        for path in directory.iterdir()
        if path.is_file() and TIMESTAMPED_COPY.search(path.name)
    )


def snapshot_row(**overrides) -> dict:
    row = {
        "snapshot_id": "2026-08-01T15:00:00+00:00:ABC",
        "ticker": "ABC",
        "generated_at": "2026-08-01T15:00:00+00:00",
        "captured_at": "2026-08-01T15:00:01+00:00",
        "target_model_version": TARGET_MODEL_VERSION,
        "target1_source": "observed_resistance",
        "observed_resistance_levels": ["110"],
        "lists": ["swing"],
        "entry": "100",
        "stop": "95",
        "target1": "110",
        "target2": "120",
        "r_to_target1": 2.0,
    }
    row.update(overrides)
    return row


def heredoc_that_writes_snapshots(script: str) -> tuple[list[str], str]:
    matches = re.finditer(r"python3 - (?P<args>.*?) <<'PY'\n(?P<body>.*?)\nPY\n", script, re.S)
    for match in matches:
        if "snapshot_log_path" in match.group("body"):
            tokens = shlex.split(match.group("args"))
            return tokens, match.group("body")
    raise AssertionError("refresh script is missing the snapshot heredoc")


class ResultArchiveRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.outcomes = load_module("retention_outcomes", ROOT / "update_signal_outcomes.py")
        cls.stats = load_module("retention_stats", ROOT / "update_pattern_stats.py")

    def test_outcome_refresh_keeps_ledger_and_latest_without_a_dated_copy(self):
        with mock.patch.object(self.outcomes, "fetch_daily_bars", return_value=[]):
            with self._temp_results() as results:
                snapshots = results / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
                outcomes = results / f"signal_outcomes_{TARGET_MODEL_VERSION}.jsonl"
                latest = results / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
                snapshots.write_text(json.dumps(snapshot_row()) + "\n")

                first = self._run_outcomes(results, snapshots, outcomes, latest)
                self.assertEqual(first["changed_appended"], 1)
                self.assertIsNone(first["run_file"])
                self.assertEqual(timestamped_copies(results), [])
                self.assertTrue(latest.is_file())
                latest_payload = json.loads(latest.read_text())
                self.assertEqual(latest_payload["count"], 1)
                self.assertEqual(latest_payload["outcomes"][0]["snapshot_id"], snapshot_row()["snapshot_id"])
                self.assertEqual(latest_payload["outcomes"][0]["outcome_label"], "open_pending")
                ledger_lines = [line for line in outcomes.read_text().splitlines() if line.strip()]
                self.assertEqual(len(ledger_lines), 1)
                self.assertEqual(json.loads(ledger_lines[0])["outcome_label"], "open_pending")

                second = self._run_outcomes(results, snapshots, outcomes, latest)
                self.assertEqual(second["changed_appended"], 0)
                self.assertEqual(timestamped_copies(results), [])
                self.assertEqual(len([line for line in outcomes.read_text().splitlines() if line.strip()]), 1)
                rewritten = json.loads(latest.read_text())
                self.assertEqual(rewritten["count"], 1)
                self.assertEqual(rewritten["outcomes"][0]["snapshot_id"], snapshot_row()["snapshot_id"])

    def test_pattern_stats_refresh_keeps_the_current_file_without_a_dated_copy(self):
        with self._temp_results() as results:
            snapshots = results / f"signal_snapshots_{TARGET_MODEL_VERSION}.jsonl"
            outcomes_latest = results / f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json"
            out = results / "pattern_stats.json"
            row = snapshot_row()
            snapshots.write_text(json.dumps(row) + "\n")
            outcomes_latest.write_text(json.dumps({
                "outcomes": [{
                    "snapshot_id": row["snapshot_id"],
                    "ticker": "ABC",
                    "generated_at": row["generated_at"],
                    "target_model_version": TARGET_MODEL_VERSION,
                    "outcome_label": "open_pending",
                    "lists": ["swing"],
                    "horizon_days": 3,
                }],
            }))

            with redirect_stdout(io.StringIO()) as captured:
                code = self.stats.run(SimpleNamespace(
                    snapshots=snapshots,
                    outcomes_latest=outcomes_latest,
                    out=out,
                ))

            self.assertEqual(code, 0)
            report = json.loads(captured.getvalue())
            self.assertEqual(report["deduped_observation_count"], 1)
            self.assertIsNone(report["run_file"])
            self.assertEqual(report["out"], str(out))
            self.assertEqual(timestamped_copies(results), [])
            written = [path.name for path in results.iterdir() if path.suffix == ".json"]
            self.assertCountEqual(written, [
                f"signal_outcomes_{TARGET_MODEL_VERSION}_latest.json",
                "pattern_stats.json",
            ])
            payload = json.loads(out.read_text())
            self.assertEqual(payload["target_model_version"], TARGET_MODEL_VERSION)
            self.assertEqual(payload["source"]["snapshots"], str(snapshots))
            self.assertEqual(payload["source"]["outcomes_latest"], str(outcomes_latest))
            self.assertEqual(payload["overall"]["sample_size"], 1)
            self.assertEqual(payload["overall"]["pending_sample_size"], 1)

    def test_refresh_runners_append_the_snapshot_ledger_without_a_dated_copy(self):
        for name in ("run_signal_desk_refresh.sh", "run_signal_desk_refresh_vps.sh"):
            script = (ROOT / name).read_text()
            with self.subTest(name=name):
                self.assertIn("signal_snapshots_${TARGET_MODEL_VERSION}.jsonl", script)
                self.assertIn("signal_snapshots_${TARGET_MODEL_VERSION}_latest.json", script)
                # The live runners still pass a timestamped path into the embedded
                # script. They do not write that file.
                self.assertIn('SNAPSHOT_RUN="$RESULT_DIR/signal_snapshots_${TARGET_MODEL_VERSION}_${TS}.json"', script)

                args, body = heredoc_that_writes_snapshots(script)
                argv_uses = {int(index) for index in re.findall(r"sys\.argv\[(\d+)\]", body)}
                self.assertEqual(argv_uses, set(range(1, len(args) + 1)))
                self.assertIn("snapshot_run_path", body)
                self.assertIn('snapshot_log_path.open("a")', body)
                self.assertIn("snapshot_latest_path.write_text", body)
                self.assertNotIn("snapshot_run_path.write_text", body)
                self.assertNotIn("snapshot_run_path.write_bytes", body)

    def _run_outcomes(self, results: Path, snapshots: Path, outcomes: Path, latest: Path) -> dict:
        with redirect_stdout(io.StringIO()) as captured:
            code = self.outcomes.run(SimpleNamespace(
                results_dir=results,
                snapshots=snapshots,
                outcomes=outcomes,
                latest=latest,
                limit=0,
                now="2026-08-10T00:00:00+00:00",
                dry_run=False,
            ))
        self.assertEqual(code, 0)
        return json.loads(captured.getvalue())

    def _temp_results(self):
        directory = tempfile.TemporaryDirectory(prefix="signaldesk-results-")
        self.addCleanup(directory.cleanup)
        return _ResultsDir(directory)


class _ResultsDir:
    def __init__(self, directory: tempfile.TemporaryDirectory):
        self._directory = directory

    def __enter__(self) -> Path:
        return Path(self._directory.name)

    def __exit__(self, *_args) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
