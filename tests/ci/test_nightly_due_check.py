import importlib.util
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "nightly_due_check.py"
SPEC = importlib.util.spec_from_file_location("nightly_due_check", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
nightly_due_check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nightly_due_check)

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def scheduled_run(run_id, created_at, conclusion="success", versions="success"):
    return {
        "id": run_id,
        "created_at": created_at,
        "conclusion": conclusion,
        "versions_conclusion": versions,
    }


class DueDecisionTests(unittest.TestCase):
    def test_non_schedule_event_runs_without_a_lookup(self):
        due, reason = nightly_due_check.determine_due(
            event="push", runs=[], current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("push", reason)

    def test_no_previous_dependency_run_is_due(self):
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=[], current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("no previous", reason)

    def test_fresh_successful_dependency_run_skips(self):
        runs = [scheduled_run(2, "2026-12-12T13:00:00Z")]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertFalse(due)
        self.assertIn("23.0h", reason)

    def test_stale_successful_dependency_run_is_due(self):
        runs = [scheduled_run(2, "2026-12-12T09:00:00Z")]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("27.0h", reason)

    def test_recent_failed_dependency_run_is_due(self):
        runs = [scheduled_run(2, "2026-12-13T11:00:00Z", conclusion="failure")]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("did not succeed", reason)

    def test_fresh_skip_runs_do_not_reset_the_dependency_window(self):
        runs = [
            scheduled_run(4, "2026-12-13T11:00:00Z", versions="skipped"),
            scheduled_run(3, "2026-12-13T10:00:00Z", versions="skipped"),
            scheduled_run(2, "2026-12-12T09:00:00Z"),
        ]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="5", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("run 2", reason)

    def test_failed_gate_with_skipped_versions_is_not_ignored(self):
        runs = [scheduled_run(2, "2026-12-13T11:00:00Z", conclusion="failure", versions="skipped")]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("did not succeed", reason)

    def test_current_run_is_excluded(self):
        runs = [scheduled_run(1, "2026-12-13T12:00:00Z")]
        due, _ = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)

    def test_exact_threshold_is_due(self):
        runs = [scheduled_run(2, "2026-12-12T10:00:00Z")]
        due, _ = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)

    def test_future_timestamp_is_due(self):
        runs = [scheduled_run(2, "2026-12-13T13:00:00Z")]
        due, reason = nightly_due_check.determine_due(
            event="schedule", runs=runs, current_run_id="1", now=NOW, threshold_hours=26
        )
        self.assertTrue(due)
        self.assertIn("future", reason)


class CommandTests(unittest.TestCase):
    def test_main_writes_skip_output_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            summary = Path(tmp) / "summary"
            output.touch()
            summary.touch()
            fetcher = mock.Mock(return_value=[scheduled_run(2, "2026-12-12T13:00:00Z")])
            result = nightly_due_check.main(
                [
                    "--event", "schedule", "--repository", "Seeeaaa/jlpe", "--run-id", "1",
                    "--output", str(output), "--summary", str(summary), "--now", "2026-12-13T12:00:00Z",
                ],
                fetcher=fetcher,
            )
            self.assertEqual(result, 0)
            self.assertIn("due=false", output.read_text())
            self.assertIn("Decision: skip", summary.read_text())
            fetcher.assert_called_once()

    def test_lookup_failure_fails_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            summary = Path(tmp) / "summary"
            output.touch()
            summary.touch()
            fetcher = mock.Mock(side_effect=OSError("API unavailable"))
            result = nightly_due_check.main(
                [
                    "--event", "schedule", "--repository", "Seeeaaa/jlpe", "--run-id", "1",
                    "--output", str(output), "--summary", str(summary), "--now", "2026-12-13T12:00:00Z",
                ],
                fetcher=fetcher,
            )
            self.assertEqual(result, 0)
            self.assertIn("due=true", output.read_text())
            self.assertIn("lookup failed", summary.read_text())

    def test_missing_created_at_fails_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            summary = Path(tmp) / "summary"
            output.touch()
            summary.touch()
            fetcher = mock.Mock(return_value=[scheduled_run(2, None)])
            result = nightly_due_check.main(
                [
                    "--event", "schedule", "--repository", "Seeeaaa/jlpe", "--run-id", "1",
                    "--output", str(output), "--summary", str(summary), "--now", "2026-12-13T12:00:00Z",
                ],
                fetcher=fetcher,
            )
            self.assertEqual(result, 0)
            self.assertIn("due=true", output.read_text())
            self.assertIn("lookup failed", summary.read_text())


class WorkflowWiringTests(unittest.TestCase):
    def test_hourly_gate_controls_versions_without_a_pat(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "check-upstream.yml").read_text()
        self.assertIn('- cron: "23 * * * *"', workflow)
        self.assertIn("  schedule-gate:\n", workflow)
        self.assertIn("      actions: read\n", workflow)
        self.assertIn("  versions:\n    needs: schedule-gate\n", workflow)
        self.assertIn("needs.schedule-gate.outputs.due == 'true'", workflow)
        self.assertIn("--output \"$GITHUB_OUTPUT\"", workflow)
        self.assertIn("--summary \"$GITHUB_STEP_SUMMARY\"", workflow)
        self.assertIn("SCHEDULE_CRON: ${{ github.event.schedule }}", workflow)
        self.assertIn('--schedule-cron "$SCHEDULE_CRON"', workflow)


if __name__ == "__main__":
    unittest.main()
