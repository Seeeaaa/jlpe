#!/usr/bin/env python3
"""Run scheduled or event-driven dependency work only when it is stale."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_THRESHOLD_HOURS = 26
GATED_EVENTS = {"schedule", "workflow_run"}
DEPENDENCY_EVENTS = {"push", "schedule", "workflow_run"}
PAGE_SIZE = 30


def is_dependency_candidate(run: dict) -> bool:
    if not isinstance(run, dict):
        raise ValueError("workflow run entry must be an object")
    if run.get("event") not in DEPENDENCY_EVENTS or run.get("head_branch") != "main":
        return False
    return not (run.get("conclusion") == "success" and run.get("versions_conclusion") == "skipped")


def list_field(payload: object, key: str, context: str) -> list:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ValueError(f"{context} must be an object containing a {key} array")
    return payload[key]


def parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"timestamp must be a string, got {type(value).__name__}")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp has no timezone: {value}")
    return parsed.astimezone(timezone.utc)


def determine_due(
    *,
    event: str,
    runs: list[dict],
    current_run_id: str,
    now: datetime,
    threshold_hours: int,
) -> tuple[bool, str]:
    if event not in GATED_EVENTS:
        return True, f"event is {event}; freshness gating does not apply"

    candidates = []
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("workflow run entry must be an object")
        if str(run.get("id")) == str(current_run_id):
            continue
        if not is_dependency_candidate(run):
            continue
        candidates.append((parse_timestamp(run["created_at"]), run))

    if not candidates:
        return True, "no previous completed dependency run was found; running scheduled checks"

    candidates.sort(key=lambda item: item[0], reverse=True)
    created_at, latest = candidates[0]
    run_id = latest.get("id", "unknown")
    run_conclusion = latest.get("conclusion", "unknown")
    versions_conclusion = latest.get("versions_conclusion", "unknown")
    if run_conclusion != "success" or versions_conclusion != "success":
        return True, (
            f"last dependency run {run_id} did not succeed "
            f"(run={run_conclusion}, versions={versions_conclusion}); running scheduled checks"
        )

    age_hours = (now - created_at).total_seconds() / 3600
    if age_hours < 0:
        return True, f"dependency run {run_id} has a future creation timestamp; freshness cannot be proven"
    if age_hours >= threshold_hours:
        return True, (
            f"last dependency run {run_id} is {age_hours:.1f}h old, "
            f"at or beyond the {threshold_hours}h freshness window"
        )
    return False, (
        f"last successful dependency run {run_id} is {age_hours:.1f}h old, "
        f"below the {threshold_hours}h freshness window"
    )


class GitHubClient:
    def __init__(self, *, token: str, api_url: str = "https://api.github.com") -> None:
        self.token = token
        self.api_url = api_url.rstrip("/")

    def _get(self, path: str) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "jlpe-nightly-due-check",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(f"{self.api_url}{path}", headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def recent_runs(
        self,
        *,
        repository: str,
        workflow: str,
        current_run_id: str,
        now: datetime,
        threshold_hours: int,
    ) -> list[dict]:
        repository_path = urllib.parse.quote(repository, safe="/")
        workflow_path = urllib.parse.quote(workflow, safe="")
        cutoff = now.timestamp() - threshold_hours * 3600
        enriched = []
        for page in range(1, 101):
            payload = self._get(
                f"/repos/{repository_path}/actions/workflows/{workflow_path}/runs"
                f"?status=completed&per_page={PAGE_SIZE}&page={page}"
            )
            runs = list_field(payload, "workflow_runs", "workflow history")
            if not runs:
                break
            for run in runs:
                if not isinstance(run, dict):
                    raise ValueError("workflow run entry must be an object")
                run_id = str(run.get("id"))
                if run_id == str(current_run_id):
                    continue
                created_at = parse_timestamp(run.get("created_at"))
                if created_at.timestamp() < cutoff:
                    return enriched
                if run.get("event") not in DEPENDENCY_EVENTS or run.get("head_branch") != "main":
                    continue
                jobs_payload = self._get(
                    f"/repos/{repository_path}/actions/runs/{run_id}/jobs?per_page=100"
                )
                jobs = list_field(jobs_payload, "jobs", f"jobs for run {run_id}")
                for job in jobs:
                    if not isinstance(job, dict):
                        raise ValueError(f"job entry for run {run_id} must be an object")
                versions = next((job for job in jobs if job.get("name") == "versions"), None)
                enriched_run = {
                    "id": run.get("id"),
                    "event": run.get("event"),
                    "head_branch": run.get("head_branch"),
                    "created_at": run.get("created_at"),
                    "conclusion": run.get("conclusion"),
                    "versions_conclusion": versions.get("conclusion") if versions else "missing",
                }
                enriched.append(enriched_run)
                if is_dependency_candidate(enriched_run):
                    return enriched
            if len(runs) < PAGE_SIZE:
                break
        return enriched


def fetch_runs(args: argparse.Namespace, now: datetime) -> list[dict]:
    client = GitHubClient(token=os.environ.get("GH_TOKEN", ""), api_url=args.api_url)
    return client.recent_runs(
        repository=args.repository,
        workflow=args.workflow,
        current_run_id=args.run_id,
        now=now,
        threshold_hours=args.threshold_hours,
    )


def write_result(*, output: Path, summary: Path, due: bool, reason: str, threshold_hours: int) -> None:
    one_line_reason = " ".join(reason.splitlines())
    with output.open("a", encoding="utf-8") as handle:
        handle.write(f"due={'true' if due else 'false'}\n")
        handle.write(f"reason={one_line_reason}\n")
    with summary.open("a", encoding="utf-8") as handle:
        handle.write("# Dependency freshness gate\n\n")
        handle.write(f"- Decision: {'run' if due else 'skip'}\n")
        handle.write(f"- Reason: {reason}\n")
        handle.write(f"- Freshness window: {threshold_hours} hours\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", default="check-upstream.yml")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--threshold-hours", type=int, default=DEFAULT_THRESHOLD_HOURS)
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    parser.add_argument("--now", help="ISO timestamp for deterministic tests")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None, *, fetcher=None) -> int:
    args = build_parser().parse_args(argv)
    now = parse_timestamp(args.now) if args.now else datetime.now(timezone.utc)
    try:
        if args.event in GATED_EVENTS:
            runs = fetcher(args) if fetcher else fetch_runs(args, now)
        else:
            runs = []
        due, reason = determine_due(
            event=args.event,
            runs=runs,
            current_run_id=args.run_id,
            now=now,
            threshold_hours=args.threshold_hours,
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        due = True
        reason = f"dependency freshness lookup failed ({error}); running dependency checks"
    write_result(
        output=args.output,
        summary=args.summary,
        due=due,
        reason=reason,
        threshold_hours=args.threshold_hours,
    )
    print(f"due={'true' if due else 'false'}: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
