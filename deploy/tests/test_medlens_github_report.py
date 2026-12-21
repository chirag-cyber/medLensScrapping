import re
import subprocess
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "medlens-github"


def _extract_awk_program() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    match = re.search(
        r'journalctl -u "\$unit" --since "@\$started" --no-pager -o cat \| awk \'\n(.*?)\n\'\)',
        text,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("Could not locate journal awk filter in deploy/medlens-github")
    return match.group(1)


def _filter_journal(lines: list[str]) -> list[str]:
    proc = subprocess.run(
        ["awk", _extract_awk_program()],
        input="\n".join(lines) + "\n",
        text=True,
        capture_output=True,
        check=True,
    )
    return [line for line in proc.stdout.splitlines() if line]


class VendorSaltReportFilterTests(unittest.TestCase):
    def test_allows_exact_numeric_vendor_salt_summary(self):
        line = (
            "2026-12-21 21:55:01,123 - INFO - Vendor-salt sync finished: "
            "{'claimed': 5, 'resolved': 3, 'retried': 1, 'not_found': 1, "
            "'failed': 0, 'dry_run_candidates': 0}"
        )
        self.assertEqual(
            _filter_journal([line]),
            [
                "Vendor-salt sync finished: {'claimed': 5, 'resolved': 3, "
                "'retried': 1, 'not_found': 1, 'failed': 0, 'dry_run_candidates': 0}"
            ],
        )

    def test_blocks_extra_non_numeric_missing_or_injected_fields(self):
        prefix = "2026-12-21 21:55:01,123 - INFO - Vendor-salt sync finished: "
        rejected = [
            prefix + "{'claimed': 1, 'resolved': 1, 'retried': 0, 'not_found': 0, 'failed': 0, 'dry_run_candidates': 0, 'extra': 'leak'}",
            prefix + "{'claimed': 1, 'resolved': 'RIFAGUT 400', 'retried': 0, 'not_found': 0, 'failed': 0, 'dry_run_candidates': 0}",
            prefix + "{'claimed': 1, 'resolved': 0, 'retried': 0, 'not_found': 0, 'failed': 0, 'dry_run_candidates': 0, 'error': 'MONGO_URL=secret'}",
            prefix + "{'claimed': -1, 'resolved': 0, 'retried': 0, 'not_found': 0, 'failed': 0, 'dry_run_candidates': 0}",
            prefix + "{'claimed': 1.5, 'resolved': 0, 'retried': 0, 'not_found': 0, 'failed': 0, 'dry_run_candidates': 0}",
            prefix + "{'claimed': 1, 'resolved': 0}",
            prefix + "{anything sensitive}",
        ]
        self.assertEqual(_filter_journal(rejected), [])

    def test_existing_hot_and_shard_summaries_unchanged(self):
        lines = [
            "2026-12-21 08:10:00,000 - INFO - Hot sync finished: {'total': 10, 'success': 9, 'failed': 1}",
            "2026-12-21 13:20:00,000 - INFO - Shard sync finished: {'total': 20, 'success': 20, 'failed': 0}",
        ]
        self.assertEqual(
            _filter_journal(lines),
            [
                "Hot sync finished: {'total': 10, 'success': 9, 'failed': 1}",
                "Shard sync finished: {'total': 20, 'success': 20, 'failed': 0}",
            ],
        )


if __name__ == "__main__":
    unittest.main()
