import csv
import datetime as dt
import tempfile
import unittest
import zipfile
from pathlib import Path

import update_13f_context as sec13f


SUBMISSION_FIELDS = ["ACCESSION_NUMBER", "FILING_DATE", "SUBMISSIONTYPE", "CIK", "PERIODOFREPORT"]
INFOTABLE_FIELDS = ["ACCESSION_NUMBER", "INFOTABLE_SK", "NAMEOFISSUER", "TITLEOFCLASS", "CUSIP", "FIGI", "VALUE", "SSHPRNAMT", "SSHPRNAMTTYPE", "PUTCALL", "INVESTMENTDISCRETION", "OTHERMANAGER", "VOTING_AUTH_SOLE", "VOTING_AUTH_SHARED", "VOTING_AUTH_NONE"]


def write_archive(path: Path, submissions: list[dict], holdings: list[dict]) -> None:
    with zipfile.ZipFile(path, "w") as bundle:
        for name, fields, rows in [("SUBMISSION.tsv", SUBMISSION_FIELDS, submissions), ("INFOTABLE.tsv", INFOTABLE_FIELDS, holdings)]:
            with tempfile.NamedTemporaryFile("w", newline="", delete=False) as raw:
                writer = csv.DictWriter(raw, fieldnames=fields, delimiter="\t")
                writer.writeheader()
                writer.writerows(rows)
                temporary = Path(raw.name)
            bundle.write(temporary, name)
            temporary.unlink()


def filing(accession: str, period: str, filed: str) -> dict:
    return {"ACCESSION_NUMBER": accession, "FILING_DATE": filed, "SUBMISSIONTYPE": "13F-HR", "CIK": "0001067983", "PERIODOFREPORT": period}


def holding(accession: str, issuer: str, cusip: str, shares: int, value: int) -> dict:
    return {"ACCESSION_NUMBER": accession, "INFOTABLE_SK": "1", "NAMEOFISSUER": issuer, "TITLEOFCLASS": "COM", "CUSIP": cusip, "FIGI": "", "VALUE": str(value), "SSHPRNAMT": str(shares), "SSHPRNAMTTYPE": "SH", "PUTCALL": "", "INVESTMENTDISCRETION": "SOLE", "OTHERMANAGER": "", "VOTING_AUTH_SOLE": str(shares), "VOTING_AUTH_SHARED": "0", "VOTING_AUTH_NONE": "0"}


class Sec13FContextTests(unittest.TestCase):
    def test_builds_add_and_exit_from_two_periods(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            latest = root / "01mar2026-31may2026_form13f.zip"
            prior = root / "01dec2025-28feb2026_form13f.zip"
            current_accession = "0001067983-26-000001"
            prior_accession = "0001067983-26-000002"
            write_archive(
                latest,
                [filing(current_accession, "31-MAR-2026", "15-MAY-2026")],
                [
                    holding(current_accession, "ALPHABET INC", "02079K305", 100, 30_000),
                    # An untracked manager row gives dynamic issuer mapping for a fully exited ticker.
                    holding("0009999999-26-000001", "BOEING CO", "097023105", 10, 2_000),
                ],
            )
            write_archive(
                prior,
                [filing(prior_accession, "31-DEC-2025", "14-FEB-2026")],
                [
                    holding(prior_accession, "ALPHABET INC", "02079K305", 80, 20_000),
                    holding(prior_accession, "BOEING CO", "097023105", 50, 10_000),
                ],
            )
            payload = sec13f.build_context(
                [{"ticker": "GOOGL", "company": "Alphabet"}, {"ticker": "BA", "company": "Boeing"}],
                [latest, prior],
                [latest.as_uri(), prior.as_uri()],
                checked_at=dt.datetime(2026, 8, 4, tzinfo=dt.UTC),
            )

        googl = payload["summaries"]["GOOGL"]["recent_filings"][0]
        self.assertEqual(googl["change_type"], "added")
        self.assertEqual(googl["share_change"], 20)
        self.assertEqual(googl["change_pct"], 25.0)
        self.assertEqual(googl["period_of_report"], "2026-03-31")
        self.assertIn("000106798326000001", googl["source_url"])

        ba = payload["summaries"]["BA"]["recent_filings"][0]
        self.assertEqual(ba["change_type"], "exited")
        self.assertEqual(ba["shares"], 0)
        self.assertEqual(ba["share_change"], -50)
        self.assertEqual(payload["freshness"]["status"], "current")
        self.assertEqual(payload["freshness"]["next_expected_by"], "2026-08-14")
        self.assertEqual(payload["coverage"]["mapped_tickers"], 2)

    def test_common_symbol_does_not_drive_issuer_mapping(self):
        self.assertEqual(sec13f.normalize_words("ServiceNow Inc"), "servicenow")
        self.assertEqual(sec13f.classify_change(0, 100), ("exited", -100.0))
        self.assertEqual(sec13f.classify_change(100, 0), ("new", None))

    def test_cached_archive_detects_same_url_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "quarter_form13f.zip"
            write_archive(archive, [], [])
            remote = {"last_modified": "Thu, 04 Jun 2026 17:38:20 GMT", "content_length": archive.stat().st_size}
            self.assertTrue(sec13f.archive_is_current(archive, {}, remote))
            self.assertTrue(sec13f.archive_is_current(archive, dict(remote), remote))
            revised = {**remote, "last_modified": "Fri, 05 Jun 2026 17:38:20 GMT"}
            self.assertFalse(sec13f.archive_is_current(archive, remote, revised))
            resized = {**remote, "content_length": archive.stat().st_size + 1}
            self.assertFalse(sec13f.archive_is_current(archive, remote, resized))


if __name__ == "__main__":
    unittest.main()
