"""Update open PR branches with main while preserving CPR race safeguards.

create-pull-request rebuilds its branches from current main and force-pushes
with lease. Merging main into those branches while their owner workflow is
running can move the fetched ref and break that push. CPR branches are merged
only while both owner workflows are idle; Dependabot branches are always
eligible. The pull_request event is a read-only self-test and never merges.
"""

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

CPR_BRANCH_RE = re.compile(
    r"^(upgrade-intermediate-deps|bump-(python|uv)-version|enable-dep-[^/]+|migrate-python-[^/]+|wake-dependabot)$"
)
OWNER_WORKFLOWS = ("check-upstream.yml", "wake-dependabot.yml")


class ApiError(RuntimeError):
    """GitHub returned an HTTP error without exposing the request token."""

    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


class GitHubClient:
    """Small GitHub REST client using only the Python standard library."""

    def __init__(self, *, token: str):
        self.token = token

    def _request(self, method: str, path: str, payload: dict | None = None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.github.com{path}",
            data=body,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "jlpe-update-pr-branches",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raw = error.read()
            error.close()
            try:
                message = json.loads(raw).get("message") or str(error)
            except (json.JSONDecodeError, AttributeError):
                message = raw.decode("utf-8", errors="replace") or str(error)
            raise ApiError(error.code, message) from None
        except urllib.error.URLError as error:
            raise ApiError(None, str(error.reason)) from None
        except (TimeoutError, http.client.HTTPException) as error:
            message = str(error) or error.__class__.__name__
            raise ApiError(None, message) from None
        return status, json.loads(raw) if raw else None

    def _paginate(self, path: str, collection_key: str | None = None) -> list:
        results = []
        page = 1
        separator = "&" if "?" in path else "?"
        while True:
            _, payload = self._request(
                "GET",
                f"{path}{separator}per_page=100&page={page}",
            )
            items = payload if collection_key is None else payload[collection_key]
            results.extend(items)
            if len(items) < 100:
                return results
            page += 1

    def list_open_prs(self, repository: str) -> list[dict]:
        return self._paginate(f"/repos/{repository}/pulls?state=open&base=main")

    def owner_is_running(self, repository: str) -> bool:
        for status in ("queued", "in_progress"):
            for workflow_id in OWNER_WORKFLOWS:
                runs = self._paginate(
                    f"/repos/{repository}/actions/workflows/{workflow_id}/runs?status={status}",
                    collection_key="workflow_runs",
                )
                if runs:
                    print(f"owner workflow {workflow_id} has {len(runs)} run(s) with status {status}")
                    return True
        return False

    def merge_main(self, repository: str, branch: str) -> int:
        status, _ = self._request(
            "POST",
            f"/repos/{repository}/merges",
            {
                "base": branch,
                "head": "main",
                "commit_message": "chore: merge main into PR branch [dependabot skip]",
            },
        )
        return status


class BranchUpdateError(RuntimeError):
    """A branch-update run could not complete safely."""


class BranchUpdater:
    def __init__(self, *, client, repository: str, is_test_run: bool, summary_path: Path | None = None):
        self.client = client
        self.repository = repository
        self.is_test_run = is_test_run
        self.summary_path = summary_path
        self.counts = {name: 0 for name in ("updated", "current", "conflict", "skipped", "error")}
        self.errors = []

    def run(self, *, pat_available: str) -> dict[str, int]:
        if not self.is_test_run and pat_available != "true":
            raise BranchUpdateError("PAT_FOR_BOTS is required for non-test branch updates")

        prs = self.client.list_open_prs(self.repository)
        owner_running = False if self.is_test_run else self.client.owner_is_running(self.repository)
        for pr in prs:
            branch = pr["head"]["ref"]
            if CPR_BRANCH_RE.fullmatch(branch):
                if owner_running:
                    self.counts["skipped"] += 1
                    print(f"Skipped PR #{pr['number']}: CPR branch '{branch}', owner workflow currently running (race window open)")
                    continue
                if self.is_test_run:
                    print(f"[test run] would update CPR PR #{pr['number']} (owner idle: safe to merge main into '{branch}')")
                    continue
            elif self.is_test_run:
                print(f"[test run] would update PR #{pr['number']}")
                continue

            if not self.is_test_run:
                self._merge_main(pr)
        if not self.is_test_run:
            self._write_summary()
        if self.errors:
            raise BranchUpdateError(
                f"Branch updates failed for {len(self.errors)} PR(s): {' | '.join(self.errors)}"
            )
        return self.counts

    def _write_summary(self) -> None:
        lines = ["| result | count |", "| - | - |"]
        lines.extend(f"| {name} | {self.counts[name]} |" for name in ("updated", "current", "conflict", "skipped", "error"))
        lines.append("")
        summary = "\n".join(lines)
        if self.summary_path is not None:
            with self.summary_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(summary)
        print(
            "Branch update summary: "
            + ", ".join(f"{name}={self.counts[name]}" for name in ("updated", "current", "conflict", "skipped", "error"))
        )

    def _merge_main(self, pr: dict) -> None:
        branch = pr["head"]["ref"]
        try:
            status = self.client.merge_main(self.repository, branch)
            if status == 204:
                self.counts["current"] += 1
                print(f"PR #{pr['number']}: branch '{branch}' is already current with main")
            else:
                self.counts["updated"] += 1
                print(f"Updated PR #{pr['number']}: branch '{branch}' now current with main")
        except ApiError as error:
            if error.status == 409:
                self.counts["conflict"] += 1
                print(f"Skipped PR #{pr['number']}: merge conflict")
                return
            self.counts["error"] += 1
            self.errors.append(
                f"PR #{pr['number']} ({branch}): HTTP {error.status or 'unknown'}: {error}"
            )
            print(f"::error::Failed to update PR #{pr['number']}: {error}", file=sys.stderr)


def main() -> int:
    repository = os.environ["GITHUB_REPOSITORY"]
    is_test_run = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    client = GitHubClient(token=token)
    updater = BranchUpdater(
        client=client,
        repository=repository,
        is_test_run=is_test_run,
        summary_path=Path(summary) if summary else None,
    )
    try:
        updater.run(pat_available=os.environ.get("PAT_AVAILABLE", "false"))
    except (BranchUpdateError, ApiError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
