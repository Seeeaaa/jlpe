"""Record and aggregate decisions made by the upstream-check workflow."""

import argparse
import json
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

DEPENDENCY_EVENTS = {"push", "schedule", "workflow_run"}
PAGE_SIZE = 30


def _list_field(payload: object, key: str, context: str) -> list:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ValueError(f"{context} must be an object containing a {key} array")
    return payload[key]


def write_record(
    *, component: str, status: str, detail: str, output: Path, pr_url: str = ""
) -> None:
    """Write one job's decision without requiring any third-party package."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {"component": component, "status": status, "detail": detail}
    if pr_url:
        payload["pr_url"] = pr_url
    output.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def load_records(directory: Path) -> dict[str, dict[str, str]]:
    """Load decision records keyed by their component name."""
    directory = Path(directory)
    records = {}
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        records[payload["component"]] = payload
    return records


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"timestamp must be a string, got {type(value).__name__}")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _time_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def _duration_text(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds()) // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _nominal_slot(created: datetime, cron: str) -> datetime | None:
    parts = cron.split()
    if len(parts) != 5 or parts[2:] != ["*", "*", "*"]:
        return None
    minute_text, hour_text = parts[:2]
    if not minute_text.isdigit() or not (hour_text == "*" or hour_text.isdigit()):
        return None
    if hour_text == "*":
        nominal = created.replace(minute=int(minute_text), second=0, microsecond=0)
        if created < nominal:
            nominal -= timedelta(hours=1)
    else:
        nominal = created.replace(hour=int(hour_text), minute=int(minute_text), second=0, microsecond=0)
        if created < nominal:
            nominal -= timedelta(days=1)
    return nominal


def _timing_lines(run: dict, previous_scheduled: dict | None, schedule_cron: str = "") -> list[str]:
    created = _timestamp(run["created_at"])
    lines = [
        f"Run: [{run['id']}]({run['html_url']})",
        f"Event: {run['event']}",
        f"Created: {_time_text(created)}",
    ]
    if run.get("run_started_at"):
        lines.append(f"Started: {_time_text(_timestamp(run['run_started_at']))}")
    if run["event"] == "schedule":
        if schedule_cron:
            nominal = _nominal_slot(created, schedule_cron)
            if nominal is None:
                lines.append(f"Schedule delay unavailable for cron: {schedule_cron}")
            else:
                lines.extend(
                    [
                        f"Nominal scheduled slot ({schedule_cron}): {_time_text(nominal)}",
                        f"Schedule delay from nominal cron slot: {_duration_text(created - nominal)}",
                    ]
                )
        else:
            nominal = created.replace(hour=20, minute=0, second=0, microsecond=0)
            if created < nominal:
                nominal -= timedelta(days=1)
            lines.extend(
                [
                    f"Nominal nightly slot (inferred): {_time_text(nominal)}",
                    f"Schedule delay from nearest nominal slot: {_duration_text(created - nominal)}",
                    "The API does not identify the intended cron occurrence.",
                ]
            )
        if previous_scheduled:
            previous_created = _timestamp(previous_scheduled["created_at"])
            lines.append(
                f"Previous dependency run: [{previous_scheduled['id']}]({previous_scheduled['html_url']}), "
                f"created {_time_text(previous_created)}, "
                f"{_duration_text(created - previous_created)} before this run"
            )
    return lines


def build_report(
    *,
    records: dict[str, dict[str, str]],
    needs: dict,
    checks: str,
    probe_matrix: list,
    run: dict | None = None,
    previous_scheduled: dict | None = None,
    schedule_cron: str = "",
) -> str:
    """Render the collected records as one GitHub step-summary document."""
    selected = {item.strip() for item in checks.split(",") if item.strip()}
    expected = [(name, "bump-base") for name in ("python", "uv") if name in selected]
    if "intermediate" in selected:
        expected.append(("intermediate", "intermediate-deps"))
    if "python-minor" in selected:
        expected.append(("python-minor", "python-minor"))
    if "probes" in selected:
        if not probe_matrix:
            expected.append(("probes", "dependency-probes"))
        else:
            expected.extend(
                (f"probe:{candidate['name']}", "probe")
                for candidate in sorted(probe_matrix, key=lambda item: item["name"])
            )

    if needs.get("versions", {}).get("result") in {"failure", "cancelled"}:
        expected.insert(0, ("versions", "versions"))

    rows = []
    created = []
    updated = []
    legacy_opened = []
    for component, job_name in expected:
        record = records.get(component)
        if record is None:
            result = needs.get(job_name, {}).get("result", "unknown")
            if component == "probes" and not probe_matrix and result == "success":
                record = {"status": "up-to-date", "detail": "no candidates in candidates.json"}
            else:
                record = {
                    "status": "error" if result in {"failure", "cancelled"} else "unknown",
                    "detail": f"decision artifact missing; {job_name} result: {result}",
                }
        rows.append((component, record["status"], record["detail"]))
        pr_url = record.get("pr_url") or "PR URL unavailable; see the job log"
        if record["status"] == "pr-created":
            created.append((component, pr_url))
        elif record["status"] == "pr-updated":
            updated.append((component, pr_url))
        elif record["status"] == "pr-opened":
            legacy_opened.append((component, pr_url))

    lines = ["# Nightly decision report", ""]
    if run:
        lines.extend(_timing_lines(run, previous_scheduled, schedule_cron))
        lines.append("")
    lines.extend([
        "| component | result | detail |",
        "| - | - | - |",
    ])
    lines.extend(
        f"| {_cell(component)} | {_cell(status)} | {_cell(detail)} |"
        for component, status, detail in rows
    )
    if created or updated or legacy_opened:
        for heading, entries in (
            ("PRs created by this run:", created),
            ("PRs updated by this run:", updated),
            ("PRs opened by this run:", legacy_opened),
        ):
            if entries:
                lines.extend(["", heading, ""])
                lines.extend(f"- {_cell(component)}: {_cell(url)}" for component, url in entries)
    else:
        lines.extend(["", "No PR was created or updated by this run."])
    return "\n".join(lines) + "\n"


def _fetch_json(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "jlpe-nightly-decision-report",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def fetch_run_context(*, repository: str, run_id: str, token: str, fetcher=None):
    """Read the current run and the preceding real dependency execution."""
    fetcher = fetcher or _fetch_json
    base = f"https://api.github.com/repos/{repository}"
    run = fetcher(f"{base}/actions/runs/{run_id}", token)
    previous = None
    if run.get("event") == "schedule":
        created_query = urlencode({"created": "<" + run["created_at"]})
        current_created = _timestamp(run["created_at"])
        for page in range(1, 101):
            payload = fetcher(
                f"{base}/actions/workflows/check-upstream.yml/runs?status=completed"
                f"&per_page={PAGE_SIZE}&page={page}&{created_query}",
                token,
            )
            candidates = _list_field(payload, "workflow_runs", "workflow history")
            if not candidates:
                break
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    raise ValueError("workflow run entry must be an object")
                if candidate.get("id") == run["id"] or _timestamp(candidate.get("created_at")) >= current_created:
                    continue
                if candidate.get("event") not in DEPENDENCY_EVENTS or candidate.get("head_branch") != "main":
                    continue
                jobs_payload = fetcher(f"{base}/actions/runs/{candidate['id']}/jobs?per_page=100", token)
                jobs = _list_field(jobs_payload, "jobs", f"jobs for run {candidate['id']}")
                for job in jobs:
                    if not isinstance(job, dict):
                        raise ValueError(f"job entry for run {candidate['id']} must be an object")
                versions = next((job for job in jobs if job.get("name") == "versions"), None)
                if versions is None or versions.get("conclusion") == "skipped":
                    continue
                return run, candidate
            if len(candidates) < PAGE_SIZE:
                break
    return run, previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    record_parser = subparsers.add_parser("record")
    record_parser.add_argument("--component", required=True)
    record_parser.add_argument("--status", required=True)
    record_parser.add_argument("--detail", required=True)
    record_parser.add_argument("--pr-url", default="")
    record_parser.add_argument("--output", required=True, type=Path)

    aggregate_parser = subparsers.add_parser("aggregate")
    aggregate_parser.add_argument("--decisions-dir", required=True, type=Path)
    aggregate_parser.add_argument("--needs-json", required=True)
    aggregate_parser.add_argument("--checks", required=True)
    aggregate_parser.add_argument("--probe-matrix", required=True)
    aggregate_parser.add_argument("--output", required=True, type=Path)
    aggregate_parser.add_argument("--repository", default="")
    aggregate_parser.add_argument("--run-id", default="")
    aggregate_parser.add_argument("--token", default="")
    aggregate_parser.add_argument("--schedule-cron", default="")
    args = parser.parse_args(argv)

    if args.command == "record":
        write_record(
            component=args.component,
            status=args.status,
            detail=args.detail,
            pr_url=args.pr_url,
            output=args.output,
        )
        return 0

    run = None
    previous_scheduled = None
    if args.repository and args.run_id:
        try:
            run, previous_scheduled = fetch_run_context(
                repository=args.repository,
                run_id=args.run_id,
                token=args.token,
            )
        except (OSError, KeyError, ValueError) as exc:
            print(f"::warning::Run metadata unavailable: {exc}")
    report = build_report(
        records=load_records(args.decisions_dir),
        needs=json.loads(args.needs_json),
        checks=args.checks,
        probe_matrix=json.loads(args.probe_matrix),
        run=run,
        previous_scheduled=previous_scheduled,
        schedule_cron=args.schedule_cron,
    )
    with args.output.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
