import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import nightly_decision  # noqa: E402 - loaded from .github/scripts, not an installed package


class NightlyDecisionTests(unittest.TestCase):
    def test_up_to_date_record_explains_why_no_pr_was_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "python.json"
            nightly_decision.write_record(
                component="python",
                status="up-to-date",
                detail="3.14.10 matches upstream; pinned digest is current",
                output=output,
            )
            records = nightly_decision.load_records(Path(tmp))

        report = nightly_decision.build_report(
            records=records,
            needs={"bump-base": {"result": "success"}},
            checks="python",
            probe_matrix=[],
        )

        self.assertIn("# Nightly decision report", report)
        self.assertIn(
            "| python | up-to-date | 3.14.10 matches upstream; pinned digest is current |",
            report,
        )
        self.assertIn("No PR was created or updated by this run.", report)

    def test_all_selected_components_and_pr_links_share_one_report(self):
        records = {
            "python": {"status": "up-to-date", "detail": "digest matches"},
            "uv": {
                "status": "pr-opened",
                "detail": "new release and digest",
                "pr_url": "https://github.com/Seeeaaa/jlpe/pull/445",
            },
            "intermediate": {"status": "up-to-date", "detail": "uv.lock unchanged"},
            "python-minor": {"status": "queued", "detail": "python 3.15.2 failed the wheel gate"},
            "probe:statsforecast": {
                "status": "queued",
                "detail": "resolved 2.0.1 below latest 2.1.1; requirements conflict",
            },
        }

        report = nightly_decision.build_report(
            records=records,
            needs={},
            checks="python,uv,intermediate,probes,python-minor",
            probe_matrix=[{"name": "statsforecast"}],
        )

        self.assertIn("| intermediate | up-to-date | uv.lock unchanged |", report)
        self.assertIn("| python-minor | queued | python 3.15.2 failed the wheel gate |", report)
        self.assertIn(
            "| probe:statsforecast | queued | resolved 2.0.1 below latest 2.1.1; requirements conflict |",
            report,
        )
        self.assertIn("PRs opened by this run:", report)
        self.assertIn("- uv: https://github.com/Seeeaaa/jlpe/pull/445", report)
        self.assertNotIn("No PR was opened by this run.", report)

    def test_schedule_delay_and_previous_run_age_are_explicit(self):
        report = nightly_decision.build_report(
            records={},
            needs={},
            checks="",
            probe_matrix=[],
            run={
                "id": 48003308021,
                "event": "schedule",
                "created_at": "2026-12-08T06:34:12Z",
                "run_started_at": "2026-12-08T06:34:15Z",
                "html_url": "https://github.com/Seeeaaa/jlpe/actions/runs/48003308021",
            },
            previous_scheduled={
                "id": 47729558169,
                "created_at": "2026-12-07T01:31:16Z",
                "html_url": "https://github.com/Seeeaaa/jlpe/actions/runs/47729558169",
            },
        )

        self.assertIn("Run: [48003308021](https://github.com/Seeeaaa/jlpe/actions/runs/48003308021)", report)
        self.assertIn("Event: schedule", report)
        self.assertIn("Created: 2026-12-08 06:34:12 UTC", report)
        self.assertIn("Nominal nightly slot (inferred): 2026-12-07 20:00:00 UTC", report)
        self.assertIn("Schedule delay from nearest nominal slot: 10h 34m", report)
        self.assertIn("The API does not identify the intended cron occurrence.", report)
        self.assertIn(
            "Previous dependency run: [47729558169](https://github.com/Seeeaaa/jlpe/actions/runs/47729558169), created 2026-12-07 01:31:16 UTC, 1d 5h 2m before this run",
            report,
        )

    def test_hourly_schedule_uses_the_actual_cron_slot(self):
        report = nightly_decision.build_report(
            records={},
            needs={},
            checks="",
            probe_matrix=[],
            run={
                "id": 48003308022,
                "event": "schedule",
                "created_at": "2026-12-08T22:23:30Z",
                "html_url": "https://example.test/hourly",
            },
            schedule_cron="23 * * * *",
        )

        self.assertIn("Nominal scheduled slot (23 * * * *): 2026-12-08 22:23:00 UTC", report)
        self.assertIn("Schedule delay from nominal cron slot: 0m", report)
        self.assertNotIn("Nominal nightly slot", report)
        self.assertNotIn("The API does not identify", report)

    def test_empty_probe_queue_is_an_explicit_up_to_date_row(self):
        report = nightly_decision.build_report(
            records={},
            needs={"dependency-probes": {"result": "success"}},
            checks="probes",
            probe_matrix=[],
        )

        self.assertIn("| probes | up-to-date | no candidates in candidates.json |", report)

    def test_cli_records_and_aggregates_without_third_party_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            decisions = Path(tmp) / "decisions"
            summary = Path(tmp) / "summary.md"
            record = decisions / "python.json"
            nightly_decision.main([
                "record",
                "--component", "python",
                "--status", "up-to-date",
                "--detail", "digest matches",
                "--output", str(record),
            ])
            nightly_decision.main([
                "aggregate",
                "--decisions-dir", str(decisions),
                "--needs-json", json.dumps({"bump-base": {"result": "success"}}),
                "--checks", "python",
                "--probe-matrix", "[]",
                "--output", str(summary),
            ])

            self.assertIn("| python | up-to-date | digest matches |", summary.read_text(encoding="utf-8"))

    def test_run_context_selects_previous_completed_scheduled_run(self):
        current = {
            "id": 48003308021,
            "event": "schedule",
            "created_at": "2026-12-08T06:34:12Z",
            "run_started_at": "2026-12-08T06:34:15Z",
            "html_url": "https://example.test/current",
        }
        previous = {
            "id": 47729558169,
            "event": "schedule",
            "head_branch": "main",
            "created_at": "2026-12-07T01:31:16Z",
            "html_url": "https://example.test/previous",
        }
        newer_rerun = {
            "id": 49999999999,
            "created_at": "2026-12-09T01:00:00Z",
            "html_url": "https://example.test/newer-rerun",
        }
        calls = []

        def fake_fetch(url, token):
            calls.append((url, token))
            if url.endswith("/actions/runs/48003308021"):
                return current
            if "/jobs" in url:
                return {"jobs": [{"name": "versions", "conclusion": "success"}]}
            return {"workflow_runs": [current, newer_rerun, previous]}

        run, previous_run = nightly_decision.fetch_run_context(
            repository="Seeeaaa/jlpe",
            run_id="48003308021",
            token="dummy",
            fetcher=fake_fetch,
        )

        self.assertEqual(run, current)
        self.assertEqual(previous_run, previous)
        self.assertEqual(calls[0][1], "dummy")
        self.assertNotIn("event=schedule", calls[1][0])
        self.assertIn("status=completed", calls[1][0])

    def test_run_context_skips_gate_only_runs_for_previous_dependency(self):
        current = {
            "id": 3,
            "event": "schedule",
            "created_at": "2026-12-08T12:23:00Z",
            "html_url": "https://example.test/current",
        }
        gate_only = {
            "id": 2,
            "event": "workflow_run",
            "head_branch": "main",
            "created_at": "2026-12-08T11:23:00Z",
            "conclusion": "success",
            "html_url": "https://example.test/gate-only",
        }
        previous = {
            "id": 1,
            "event": "workflow_run",
            "head_branch": "main",
            "created_at": "2026-12-07T20:00:00Z",
            "conclusion": "success",
            "html_url": "https://example.test/previous",
        }

        def fake_fetch(url, token):
            if url.endswith("/actions/runs/3"):
                return current
            if "/actions/runs/2/jobs" in url:
                return {"jobs": [{"name": "versions", "conclusion": "skipped"}]}
            if "/actions/runs/1/jobs" in url:
                return {"jobs": [{"name": "versions", "conclusion": "success"}]}
            return {"workflow_runs": [current, gate_only, previous]}

        _, previous_run = nightly_decision.fetch_run_context(
            repository="Seeeaaa/jlpe", run_id="3", token="dummy", fetcher=fake_fetch
        )

        self.assertEqual(previous_run, previous)

    def test_run_context_paginates_and_ignores_manual_and_non_main_runs(self):
        current = {
            "id": 5000,
            "event": "schedule",
            "head_branch": "main",
            "created_at": "2026-12-08T12:00:00Z",
            "html_url": "https://example.test/current",
        }
        previous = {
            "id": 1,
            "event": "workflow_run",
            "head_branch": "main",
            "created_at": "2026-12-08T08:00:00Z",
            "conclusion": "success",
            "html_url": "https://example.test/previous",
        }
        gate_only = [
            {
                "id": 1000 + index,
                "event": "workflow_run",
                "head_branch": "main",
                "created_at": "2026-12-08T09:00:00Z",
                "conclusion": "success",
                "html_url": f"https://example.test/gate-{index}",
            }
            for index in range(30)
        ]
        excluded = [
            {
                "id": 3,
                "event": "workflow_dispatch",
                "head_branch": "main",
                "created_at": "2026-12-08T11:00:00Z",
            },
            {
                "id": 2,
                "event": "push",
                "head_branch": "feature",
                "created_at": "2026-12-08T10:00:00Z",
            },
        ]
        calls = []

        def fake_fetch(url, token):
            calls.append(url)
            if url.endswith("/actions/runs/5000"):
                return current
            if "/jobs" in url:
                conclusion = "success" if "/actions/runs/1/jobs" in url else "skipped"
                return {"jobs": [{"name": "versions", "conclusion": conclusion}]}
            if "page=2" in url:
                return {"workflow_runs": [previous]}
            return {"workflow_runs": [current, *excluded, *gate_only]}

        _, previous_run = nightly_decision.fetch_run_context(
            repository="Seeeaaa/jlpe", run_id="5000", token="dummy", fetcher=fake_fetch
        )

        self.assertEqual(previous_run, previous)
        self.assertTrue(any("page=2" in url for url in calls))

    def test_run_context_created_upper_bound_finds_previous_beyond_newer_page(self):
        current = {
            "id": 48003308021,
            "event": "schedule",
            "created_at": "2026-12-08T06:34:12Z",
            "html_url": "https://example.test/current",
        }
        previous = {
            "id": 47729558169,
            "event": "schedule",
            "head_branch": "main",
            "created_at": "2026-12-07T01:31:16Z",
            "html_url": "https://example.test/previous",
        }
        newer_runs = [
            {
                "id": 49000000000 + offset,
                "created_at": f"2026-12-09T01:{offset:02d}:00Z",
                "html_url": f"https://example.test/newer-{offset}",
            }
            for offset in range(10)
        ]
        requested_urls = []

        def fake_fetch(url, token):
            requested_urls.append(url)
            if url.endswith("/actions/runs/48003308021"):
                return current
            if "/jobs" in url:
                return {"jobs": [{"name": "versions", "conclusion": "success"}]}
            parameters = parse_qs(urlsplit(url).query)
            candidates = (
                [previous]
                if parameters.get("created") == [f"<{current['created_at']}"]
                else [*newer_runs, previous]
            )
            return {"workflow_runs": candidates[:10]}

        _, previous_run = nightly_decision.fetch_run_context(
            repository="Seeeaaa/jlpe",
            run_id="48003308021",
            token="dummy",
            fetcher=fake_fetch,
        )

        self.assertEqual(previous_run, previous)
        self.assertIn(
            "created=%3C2026-12-08T06%3A34%3A12Z",
            requested_urls[1],
        )

    def test_cli_adds_run_timing_from_github_metadata(self):
        current = {
            "id": 48003308021,
            "event": "schedule",
            "created_at": "2026-12-08T06:34:12Z",
            "run_started_at": "2026-12-08T06:34:15Z",
            "html_url": "https://example.test/current",
        }
        original_fetch = nightly_decision._fetch_json

        def fake_fetch(url, token):
            if url.endswith("/actions/runs/48003308021"):
                return current
            return {"workflow_runs": [current]}

        nightly_decision._fetch_json = fake_fetch
        try:
            with tempfile.TemporaryDirectory() as tmp:
                summary = Path(tmp) / "summary.md"
                nightly_decision.main([
                    "aggregate",
                    "--decisions-dir", tmp,
                    "--needs-json", "{}",
                    "--checks", "",
                    "--probe-matrix", "[]",
                    "--output", str(summary),
                    "--repository", "Seeeaaa/jlpe",
                    "--run-id", "48003308021",
                    "--token", "dummy",
                ])
                report = summary.read_text(encoding="utf-8")
        finally:
            nightly_decision._fetch_json = original_fetch

        self.assertIn("Run: [48003308021](https://example.test/current)", report)
        self.assertIn("Schedule delay from nearest nominal slot: 10h 34m", report)

    def test_metadata_outage_does_not_hide_collected_decisions(self):
        original_fetch = nightly_decision._fetch_json

        def failed_fetch(url, token):
            raise OSError("API unavailable")

        nightly_decision._fetch_json = failed_fetch
        try:
            with tempfile.TemporaryDirectory() as tmp:
                summary = Path(tmp) / "summary.md"
                decisions = Path(tmp) / "decisions"
                nightly_decision.write_record(
                    component="python",
                    status="up-to-date",
                    detail="digest matches",
                    output=decisions / "python.json",
                )
                nightly_decision.main([
                    "aggregate",
                    "--decisions-dir", str(decisions),
                    "--needs-json", "{}",
                    "--checks", "python",
                    "--probe-matrix", "[]",
                    "--output", str(summary),
                    "--repository", "Seeeaaa/jlpe",
                    "--run-id", "48003308021",
                    "--token", "dummy",
                ])
                report = summary.read_text(encoding="utf-8")
        finally:
            nightly_decision._fetch_json = original_fetch

        self.assertIn("| python | up-to-date | digest matches |", report)

    def test_pr_decision_without_url_is_not_reported_as_no_pr(self):
        report = nightly_decision.build_report(
            records={"uv": {"status": "pr-opened", "detail": "branch bump-uv-version"}},
            needs={},
            checks="uv",
            probe_matrix=[],
        )

        self.assertIn("PRs opened by this run:", report)
        self.assertIn("- uv: PR URL unavailable; see the job log", report)
        self.assertNotIn("No PR was opened by this run.", report)

    def test_created_updated_and_unchanged_pr_operations_are_distinct(self):
        report = nightly_decision.build_report(
            records={
                "python": {
                    "status": "pr-created",
                    "detail": "PR created; a later step failed",
                    "pr_url": "https://example.test/pr/1",
                },
                "uv": {
                    "status": "pr-updated",
                    "detail": "existing PR updated",
                    "pr_url": "https://example.test/pr/2",
                },
                "intermediate": {
                    "status": "pr-unchanged",
                    "detail": "create-pull-request reported none",
                },
            },
            needs={},
            checks="python,uv,intermediate",
            probe_matrix=[],
        )

        self.assertIn("PRs created by this run:", report)
        self.assertIn("- python: https://example.test/pr/1", report)
        self.assertIn("PRs updated by this run:", report)
        self.assertIn("- uv: https://example.test/pr/2", report)
        self.assertIn("| intermediate | pr-unchanged | create-pull-request reported none |", report)
        self.assertNotIn("PRs opened by this run:", report)

    def test_unchanged_pr_operation_does_not_claim_a_new_pr(self):
        report = nightly_decision.build_report(
            records={"intermediate": {"status": "pr-unchanged", "detail": "no branch change"}},
            needs={},
            checks="intermediate",
            probe_matrix=[],
        )

        self.assertIn("No PR was created or updated by this run.", report)

    def test_versions_failure_is_visible_when_checks_are_unavailable(self):
        report = nightly_decision.build_report(
            records={},
            needs={"versions": {"result": "failure"}},
            checks="",
            probe_matrix=[],
        )

        self.assertIn(
            "| versions | error | decision artifact missing; versions result: failure |",
            report,
        )


if __name__ == "__main__":
    unittest.main()
