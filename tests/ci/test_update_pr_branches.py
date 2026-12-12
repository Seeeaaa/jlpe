import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import update_pr_branches


class FakeClient:
    def __init__(self, prs=None, merge_results=None, owner_running=False):
        self.prs = prs or []
        self.merge_results = merge_results or {}
        self.owner_running = owner_running
        self.list_calls = 0
        self.owner_calls = 0
        self.merge_calls = []

    def list_open_prs(self, repository):
        self.list_calls += 1
        return self.prs

    def owner_is_running(self, repository):
        self.owner_calls += 1
        return self.owner_running

    def merge_main(self, repository, branch):
        self.merge_calls.append(branch)
        result = self.merge_results.get(branch, 201)
        if isinstance(result, Exception):
            raise result
        return result


def pull_request(number, branch):
    return {"number": number, "head": {"ref": branch}}


class UpdatePrBranchesTests(unittest.TestCase):
    def test_pull_request_self_test_is_read_only(self):
        client = FakeClient([
            pull_request(1, "dependabot/uv/pandas-3.1.2"),
            pull_request(2, "upgrade-intermediate-deps"),
        ])
        updater = update_pr_branches.BranchUpdater(
            client=client,
            repository="Seeeaaa/jlpe",
            is_test_run=True,
        )

        updater.run(pat_available="false")

        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.owner_calls, 0)
        self.assertEqual(client.merge_calls, [])

    def test_non_test_without_pat_fails_before_any_api_call(self):
        client = FakeClient()
        updater = update_pr_branches.BranchUpdater(
            client=client,
            repository="Seeeaaa/jlpe",
            is_test_run=False,
        )

        with self.assertRaisesRegex(update_pr_branches.BranchUpdateError, "PAT_FOR_BOTS"):
            updater.run(pat_available="false")

        self.assertEqual(client.list_calls, 0)
        self.assertEqual(client.owner_calls, 0)
        self.assertEqual(client.merge_calls, [])

    def test_merge_outcomes_are_counted_and_errors_are_aggregated(self):
        prs = [
            pull_request(1, "dependabot/uv/updated"),
            pull_request(2, "dependabot/uv/current"),
            pull_request(3, "dependabot/uv/conflict"),
            pull_request(4, "dependabot/uv/forbidden"),
        ]
        client = FakeClient(
            prs,
            merge_results={
                "dependabot/uv/current": 204,
                "dependabot/uv/conflict": update_pr_branches.ApiError(409, "merge conflict"),
                "dependabot/uv/forbidden": update_pr_branches.ApiError(403, "forbidden"),
            },
        )
        updater = update_pr_branches.BranchUpdater(
            client=client,
            repository="Seeeaaa/jlpe",
            is_test_run=False,
        )

        with self.assertRaisesRegex(update_pr_branches.BranchUpdateError, "failed for 1 PR"):
            updater.run(pat_available="true")

        self.assertEqual(len(client.merge_calls), 4)
        self.assertEqual(
            updater.counts,
            {"updated": 1, "current": 1, "conflict": 1, "skipped": 0, "error": 1},
        )
        self.assertIn("dependabot/uv/forbidden", updater.errors[0])
        self.assertIn("403", updater.errors[0])

    def test_owner_running_skips_only_cpr_branches(self):
        client = FakeClient(
            [
                pull_request(1, "upgrade-intermediate-deps"),
                pull_request(2, "dependabot/uv/pandas-3.1.2"),
            ],
            owner_running=True,
        )
        updater = update_pr_branches.BranchUpdater(
            client=client,
            repository="Seeeaaa/jlpe",
            is_test_run=False,
        )

        updater.run(pat_available="true")

        self.assertEqual(client.merge_calls, ["dependabot/uv/pandas-3.1.2"])
        self.assertEqual(updater.counts["skipped"], 1)
        self.assertEqual(updater.counts["updated"], 1)

    def test_summary_is_written_before_aggregated_failure(self):
        client = FakeClient(
            [pull_request(4, "dependabot/uv/forbidden")],
            merge_results={
                "dependabot/uv/forbidden": update_pr_branches.ApiError(403, "forbidden"),
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            updater = update_pr_branches.BranchUpdater(
                client=client,
                repository="Seeeaaa/jlpe",
                is_test_run=False,
                summary_path=summary,
            )

            with self.assertRaises(update_pr_branches.BranchUpdateError):
                updater.run(pat_available="true")

            text = summary.read_text(encoding="utf-8")

        self.assertIn("| result | count |", text)
        self.assertIn("| updated | 0 |", text)
        self.assertIn("| current | 0 |", text)
        self.assertIn("| conflict | 0 |", text)
        self.assertIn("| skipped | 0 |", text)
        self.assertIn("| error | 1 |", text)


class FakeResponse:
    def __init__(self, status, payload=b""):
        self.status = status
        self.payload = payload

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class GitHubClientTests(unittest.TestCase):
    def test_post_request_uses_bearer_token_and_json_payload(self):
        response = FakeResponse(201, b'{"sha":"new-merge"}')
        with mock.patch("update_pr_branches.urllib.request.urlopen", return_value=response) as request:
            client = update_pr_branches.GitHubClient(token="dummy")
            status = client.merge_main("Seeeaaa/jlpe", "dependabot/uv/pandas")

        self.assertEqual(status, 201)
        http_request = request.call_args.args[0]
        self.assertEqual(http_request.method, "POST")
        self.assertEqual(http_request.full_url, "https://api.github.com/repos/Seeeaaa/jlpe/merges")
        self.assertEqual(http_request.get_header("Authorization"), "Bearer dummy")
        self.assertEqual(
            json.loads(http_request.data),
            {
                "base": "dependabot/uv/pandas",
                "head": "main",
                "commit_message": "chore: merge main into PR branch [dependabot skip]",
            },
        )

    def test_http_error_becomes_api_error_without_token_in_message(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/Seeeaaa/jlpe/merges",
            403,
            "Forbidden",
            hdrs=Message(),
            fp=io.BytesIO(b'{"message":"forbidden"}'),
        )
        with mock.patch("update_pr_branches.urllib.request.urlopen", side_effect=error):
            client = update_pr_branches.GitHubClient(token="dummy")
            with self.assertRaises(update_pr_branches.ApiError) as caught:
                client.merge_main("Seeeaaa/jlpe", "dependabot/uv/pandas")

        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(str(caught.exception), "forbidden")
        self.assertNotIn("dummy", str(caught.exception))

    def test_open_prs_are_read_from_every_page(self):
        client = update_pr_branches.GitHubClient(token="dummy")
        first_page = [pull_request(number, "dependabot/uv/example") for number in range(100)]
        with mock.patch.object(
            client,
            "_request",
            side_effect=[(200, first_page), (200, [pull_request(100, "dependabot/uv/last")])],
        ) as request:
            prs = client.list_open_prs("Seeeaaa/jlpe")

        self.assertEqual(len(prs), 101)
        self.assertEqual(prs[-1]["number"], 100)
        paths = [call.args[1] for call in request.call_args_list]
        self.assertIn("state=open", paths[0])
        self.assertIn("base=main", paths[0])
        self.assertIn("per_page=100&page=1", paths[0])
        self.assertIn("per_page=100&page=2", paths[1])

    def test_owner_running_checks_both_statuses_and_workflows(self):
        client = update_pr_branches.GitHubClient(token="dummy")
        with mock.patch.object(client, "_request", return_value=(200, {"workflow_runs": []})) as request:
            running = client.owner_is_running("Seeeaaa/jlpe")

        self.assertFalse(running)
        self.assertEqual(request.call_count, 4)
        paths = [call.args[1] for call in request.call_args_list]
        self.assertTrue(any("status=queued" in path and "check-upstream.yml" in path for path in paths))
        self.assertTrue(any("status=in_progress" in path and "wake-dependabot.yml" in path for path in paths))

    def test_owner_running_short_circuits_on_first_active_run(self):
        client = update_pr_branches.GitHubClient(token="dummy")
        with mock.patch.object(
            client,
            "_request",
            return_value=(200, {"workflow_runs": [{"id": 123}]}),
        ) as request:
            running = client.owner_is_running("Seeeaaa/jlpe")

        self.assertTrue(running)
        self.assertEqual(request.call_count, 1)


class MainTests(unittest.TestCase):
    def test_transport_failures_are_aggregated_and_later_merges_continue(self):
        unauthorized = urllib.error.HTTPError(
            "https://api.github.com/repos/Seeeaaa/jlpe/merges",
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=io.BytesIO(b'{"message":"unauthorized"}'),
        )
        server_error = urllib.error.HTTPError(
            "https://api.github.com/repos/Seeeaaa/jlpe/merges",
            500,
            "Server Error",
            hdrs=Message(),
            fp=io.BytesIO(b'{"message":"server error"}'),
        )
        client = update_pr_branches.GitHubClient(token="dummy")
        updater = update_pr_branches.BranchUpdater(
            client=client,
            repository="Seeeaaa/jlpe",
            is_test_run=False,
        )
        updater.client.list_open_prs = lambda repository: [
            pull_request(1, "dependabot/uv/timeout"),
            pull_request(2, "dependabot/uv/unauthorized"),
            pull_request(3, "dependabot/uv/server-error"),
            pull_request(4, "dependabot/uv/success"),
        ]
        updater.client.owner_is_running = lambda repository: False

        with tempfile.TemporaryDirectory() as tmp:
            updater.summary_path = Path(tmp) / "summary.md"
            with mock.patch(
                "update_pr_branches.urllib.request.urlopen",
                side_effect=[TimeoutError("timed out"), unauthorized, server_error, FakeResponse(201, b'{"sha":"merge"}')],
            ) as request, self.assertRaisesRegex(
                update_pr_branches.BranchUpdateError, "failed for 3 PR"
            ):
                updater.run(pat_available="true")
            text = updater.summary_path.read_text(encoding="utf-8")

        self.assertEqual(request.call_count, 4)
        self.assertEqual(updater.counts["updated"], 1)
        self.assertEqual(updater.counts["error"], 3)
        self.assertIn("| error | 3 |", text)

    def test_actions_environment_drives_read_only_self_test(self):
        client = FakeClient([pull_request(1, "dependabot/uv/pandas")])
        with tempfile.TemporaryDirectory() as tmp:
            environment = {
                "GITHUB_REPOSITORY": "Seeeaaa/jlpe",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md"),
                "PAT_AVAILABLE": "false",
                "GH_TOKEN": "dummy",
            }
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch(
                "update_pr_branches.GitHubClient", return_value=client
            ) as client_type:
                result = update_pr_branches.main()

        self.assertEqual(result, 0)
        client_type.assert_called_once_with(token="dummy")
        self.assertEqual(client.merge_calls, [])
        self.assertEqual(client.owner_calls, 0)


if __name__ == "__main__":
    unittest.main()
