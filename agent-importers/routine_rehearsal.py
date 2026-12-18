"""Dry-run check of routines an import just created as cron jobs: read-only, nothing runs.

For each imported routine it reads the stored job back from the target profile's cron store and
says, before the user resumes it: whether it can fire now, when it would next run (in its own pinned
zone and in this computer's local time), where results would go, and what it needs that is not
set up here (accounts left in the source product, skills the routine names that were not
imported). Uses core's own cron reader and next-run computation; never resumes, runs or edits a
job, and never touches the source product.
"""

from __future__ import annotations

import inspect
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def rehearse(report: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per routine the import created; empty when it created none."""
    items = report.get("items", [])
    jobs = [i for i in items if i.get("kind") == "routine" and i.get("status") == "imported" and i.get("job_id")]
    if not jobs:
        return []
    from cron import jobs as cron_jobs

    target = Path(report.get("target") or ".")
    rows = []
    with cron_jobs.use_cron_store(target):
        for item in jobs:
            job = cron_jobs.get_job(str(item["job_id"])) or {}
            rows.append({
                "routine": item.get("job_name") or job.get("name") or item.get("destination"),
                "job_id": item["job_id"],
                "armed": bool(job.get("enabled")) and bool(job.get("next_run_at")),
                "zone": job.get("timezone") or "",
                "next": _next_occurrence(cron_jobs, job),
                "deliver": str(job.get("deliver") or "local"),
                "output": str(target / "cron" / "output" / str(item["job_id"])),
                "accounts": _unconnected_accounts(items, str(item.get("source") or "")),
                "missing_skills": list(item.get("missing_skills") or []),
            })
    return rows


def _next_occurrence(cron_jobs: Any, job: dict[str, Any]) -> Optional[datetime]:
    """When the job would fire if resumed now: core's own computation, in the job's pinned zone."""
    schedule = job.get("schedule")
    if not isinstance(schedule, dict):
        return None
    kwargs = {"timezone": job.get("timezone")} if "timezone" in inspect.signature(
        cron_jobs.compute_next_run).parameters else {}
    value = cron_jobs.compute_next_run(schedule, None, **kwargs)
    if not value:
        return None
    # An interval or a one-shot comes back in the profile's zone, not the pinned one it is labelled with.
    nxt, zone = datetime.fromisoformat(value), job.get("timezone")
    try:
        return nxt.astimezone(ZoneInfo(zone)) if zone else nxt
    except (ZoneInfoNotFoundError, ValueError):
        return nxt


def _unconnected_accounts(items: list[dict[str, Any]], routine_source: str) -> list[str]:
    """Apps the routine's own Bot left behind because their login lives in the source product."""
    return [name for i in items if i.get("kind") == "apps" and i.get("status") == "skipped"
            and routine_source.startswith(f"{i.get('source')} /") for name in i.get("apps") or []]


def format_rows(rows: list[dict[str, Any]]) -> list[str]:
    """The rehearsal as plain lines for the import's next-steps report."""
    lines = []
    for row in rows:
        lines.append(f"{row['routine']}:")
        state = "ACTIVE: it can fire" if row["armed"] else "paused: nothing fires until you resume it"
        lines.append(f"  state: {state}")
        nxt = row["next"]
        if nxt is None:
            lines.append("  next run if resumed now: none (no further occurrence)")
        else:
            local = nxt.astimezone()
            zone = f" ({row['zone']})" if row["zone"] else ""
            lines.append(f"  next run if resumed now: {nxt:%a %Y-%m-%d %H:%M}{zone}"
                         f" = {local:%a %Y-%m-%d %H:%M} {local.tzname()} on this computer")
        if row["deliver"] == "local":
            lines.append(f"  results go to: {row['output']}/ (no messaging channel set up in this profile)")
        else:
            lines.append(f"  results go to: {row['deliver']} (this profile's home channel)")
        if row["accounts"]:
            lines.append("  not connected here (sign in before resuming if the routine uses them): "
                         + ", ".join(row["accounts"]))
        if row["missing_skills"]:
            lines.append("  skills it names that were not imported: " + ", ".join(row["missing_skills"]))
    return lines
