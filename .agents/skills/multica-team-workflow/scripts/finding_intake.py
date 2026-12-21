"""Serialize Testbot/QAbot creates on their shared Multica CONTROL, across hosts."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import multica_api
import queue_drain
from native_contract import (CONTROL_HOLDS, WORK_WINDOW_HOLD_VALUE, WORK_WINDOW_KEY,
                             matches_control, parse_work_window, scope_digest)
from runtime_bundle import installed_home

PREFIX = "mtw_finding."
FIELDS = "id,project_id,identifier,status,status_category,title,description,creator_type,creator_id"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _snapshot(project, rows):
    # Terminal rows have already been filtered. Moving between open states
    # doesn't change the material the agent reviewed.
    fingerprints = sorted(_digest({k: v for k, v in row.items() if k not in ("status", "status_category")})
                          for row in rows)
    token = ".".join(["v2", _digest(project), *fingerprints])
    # Keep --snapshot within the Windows command line budget on large projects.
    return token if len(token) <= 16000 else "strict." + _digest(token)


def _covered(reviewed, current):
    if reviewed == current:
        return True
    # Only removals are safe. New, reopened or edited issues need review,
    # even if a different issue closed and the total stayed the same.
    if not reviewed.startswith("v2.") or not current.startswith("v2."):
        return False
    _, project, *before = reviewed.split(".")
    _, now_project, *after = current.split(".")
    return project == now_project and set(after).issubset(before)


class SnapshotChanged(ValueError):
    """A moving offset may hide an issue, even when no IDs repeat."""


def _scan_once(cli, project):
    rows = {}
    seen = set()
    total = None
    paginated = False
    while True:
        page = cli("issue", "list", "--project", project, "--sort", "created_at", "--direction", "asc",
                   "--limit", "100", "--offset", str(len(seen)), "--fields", FIELDS)
        if (not isinstance(page, dict) or type(page.get("has_more")) is not bool
                or not isinstance(page.get("issues"), list) or (page["has_more"] and not page["issues"])):
            raise ValueError("Incomplete issue list")
        if not seen:
            total = page.get("total")
            paginated = page["has_more"]
        if (page.get("offset", len(seen)) != len(seen) or page.get("total") != total
                or (total is not None and (type(total) is not int or total < 0))):
            raise SnapshotChanged("Issue pagination changed")
        for row in page["issues"]:
            if (not isinstance(row, dict) or row.get("project_id") != project or not row.get("id")
                    or not row.get("status") or not row.get("title")):
                raise ValueError("Invalid issue row")
            if row["id"] in seen:
                raise SnapshotChanged("Repeated issue row")
            seen.add(row["id"])
            if row.get("status_category") in ("done", "closed") or row["status"] in ("done", "cancelled"):
                continue
            rows[row["id"]] = {k: row.get(k) for k in FIELDS.split(",")}
        if total is not None and (len(seen) > total or page["has_more"] != (len(seen) < total)):
            raise SnapshotChanged("Incomplete issue inventory")
        if not page["has_more"]:
            break
    return dict(issues=list(rows.values()), snapshot=_snapshot(project, rows.values())), paginated


def scan(cli, project):
    """Confirm paginated results before treating missing issues as closed."""
    result, paginated = _scan_once(cli, project)
    if paginated:
        # A removal and an insertion can cancel out in the server's total.
        confirmed, _ = _scan_once(cli, project)
        if confirmed["snapshot"] != result["snapshot"]:
            raise SnapshotChanged("Open issues changed during pagination")
        return confirmed
    return result


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing Run or work window timestamp")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Expected a timezone-aware timestamp")
    return dt


def _inflight_finding(cli, item, scope, agent):
    """Only the scheduled stop drains existing tasks. Never resume a rule or clear a hold."""
    window = parse_work_window(item["metadata"].get(WORK_WINDOW_KEY))
    if not window or window.get("mode") not in ("run_for", "pause_at"):
        return False
    # Dispatch writes the hold before it finishes pausing the rules and records paused_at.
    cutoff = _timestamp(window.get("pause_at"))
    if window["state"] == "paused":
        if window.get("paused_by") != "dispatch":
            return False
        actual = _timestamp(window.get("paused_at"))
        if actual < cutoff:
            return False
        cutoff = actual
    if cutoff > datetime.now(timezone.utc) or os.getenv("MULTICA_AGENT_ID", agent) != agent:
        return False

    # Some runners omit TASK_ID. In that case bind to the unique live task in this workdir.
    task_id = os.getenv("MULTICA_TASK_ID")
    directory = Path(os.getenv("MULTICA_TASK_WORK_DIR") or Path.cwd())
    tasks = cli("agent", "tasks", agent, "--limit", "200")
    live = [t for t in tasks if t.get("status") == "running" and t.get("agent_id") == agent
            and t.get("workspace_id") == item["workspace_id"] and t.get("id")
            and (t["id"] == task_id if task_id else t.get("work_dir") and Path(t["work_dir"]) == directory)]
    if len(live) != 1 or _timestamp(live[0].get("started_at")) >= cutoff:
        return False
    task = live[0]
    if task.get("issue_id"):
        source = cli("issue", "get", task["issue_id"])
        meta = source.get("metadata") or {}
        claim = json.loads(meta.get("mtw_native_claim") or "{}")
        return (source.get("id") == task["issue_id"] and source.get("project_id") == item["project_id"]
                and source.get("status") == "in_progress" and source.get("assignee_id") == agent
                and meta.get("mtw_native_scope") == scope and claim.get("control_issue") == item["id"]
                and claim.get("role") == "qa" and claim.get("agent") == agent
                and claim.get("run_id") == task["id"] and claim.get("ticket")
                and claim["ticket"] == meta.get("mtw_ticket") != meta.get("mtw_consumed"))
    home = installed_home(__file__)
    if task.get("kind") != "autopilot" or not task.get("autopilot_run_id") or not home:
        return False
    state = multica_api.load(home / "native.json")
    rule = state.get("test_autopilot_id")
    if (not rule or state.get("control_issue") != item["id"] or scope_digest(state) != scope
            or not any(n["role"] == "Testbot" and n["agent_id"] == agent for n in state["agents"])):
        return False
    runs = cli("autopilot", "runs", rule, "--limit", "20")["runs"]
    return any(r.get("id") == task["autopilot_run_id"] and r.get("autopilot_id") == rule
               and r.get("task_id") == task["id"] and r.get("status") == "running" for r in runs)


def reservations(cli, project, scope, control, agent=None):
    item = cli("issue", "get", control)
    meta = item.get("metadata") or {}
    holds = {k for k in CONTROL_HOLDS if meta.get(k)}
    if (not matches_control(item, control, project, scope) or meta.get("mtw_native_scope") != scope
            or not meta.get("mtw_dispatcher_id")):
        raise ValueError("Invalid or held CONTROL")
    if queue_drain.intake_closed(meta):
        raise queue_drain.IntakeClosed("Draining existing issues")
    if holds and not (holds == {"mtw_native_operator_hold"} and agent
                      and meta["mtw_native_operator_hold"] == WORK_WINDOW_HOLD_VALUE
                      and _inflight_finding(cli, item, scope, agent)):
        raise ValueError("Held CONTROL: no eligible in-flight finding")
    return {k: v for k, v in meta.items() if k.startswith(PREFIX)}


def submit(cli, project, scope, control, agent, snapshot, title, description, kind="bug"):
    if not all(s.strip() for s in (project, scope, control, agent, snapshot, title, description)):
        raise ValueError("Missing finding input")
    if kind not in ("bug", "opt", "refactor"):
        raise ValueError("Invalid finding kind")
    title = multica_api.issue_title(title, kind)

    def pending():
        return reservations(cli, project, scope, control, agent)

    existing = pending()
    if existing:
        return dict(status="busy", keys=sorted(existing))

    # A single last-writer-wins key is unsafe: two writers could each read back
    # their own value. Independent KV entries persist through list visibility.
    # With atomic per-key writes and fresh reads, a later contender must see
    # the earlier intent or a list that already includes the earlier create.
    nonce = uuid.uuid4().hex
    key = PREFIX + nonce
    marker = "MTW_FINDING " + nonce
    try:
        cli("issue", "metadata", "set", control, "--key", key, "--type", "string", "--value", agent)
    except Exception as exc:
        raise RuntimeError(f"Reservation unconfirmed on {control} {key}. No create attempted.") from exc
    uncertain = False
    try:
        active = pending()
        if active.get(key) != agent:
            raise RuntimeError("Missing finding reservation")
        if len(active) != 1:
            return dict(status="busy", keys=sorted(set(active) - {key}))
        try:
            current = scan(cli, project)["snapshot"]
        except SnapshotChanged:
            return dict(status="rescan")
        if not _covered(snapshot, current):
            return dict(status="rescan")

        # Scans may span multiple pages while the administrator closes intake.
        if pending().get(key) != agent:
            raise RuntimeError("Missing finding reservation")

        # Never retry create after a lost response. Reconcile by the unique
        # marker, also checking that the next scan can actually see this row.
        uncertain = True
        created_id = None
        try:
            result = cli("issue", "create", "--project", project, "--status", "todo", "--title", title,
                         "--description-stdin", "--pr-auto-complete", "off",
                         stdin=description.rstrip() + "\n\n" + marker)
            if isinstance(result, dict):
                created_id = result.get("id")
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            print(f"Create response unavailable ({type(exc).__name__}), checking {marker}.", file=sys.stderr)
        # Only the marker must be confirmed now. An unrelated edit between
        # two full scans must not strand a successful create's reservation.
        try:
            inventory, _ = _scan_once(cli, project)
        except SnapshotChanged:
            inventory, _ = _scan_once(cli, project)
        matches = [row for row in inventory["issues"]
                   if marker in (row.get("description") or "").splitlines()]
        if (len(matches) != 1 or matches[0]["creator_type"] != "agent" or matches[0]["creator_id"] != agent
                or (created_id and matches[0]["id"] != created_id)):
            raise RuntimeError("Unconfirmed finding")
        uncertain = False
        return dict(status="created", id=matches[0]["id"], identifier=matches[0]["identifier"])
    finally:
        if uncertain:
            print(f"Creation uncertain. Keep {control} {key}, reconcile {marker} before release.", file=sys.stderr)
        else:
            try:
                cli("issue", "metadata", "delete", control, "--key", key)
            except Exception as exc:
                raise RuntimeError(f"Release unconfirmed on {control} {key}. Check {marker} before retry.") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--profile")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("scan")
    create = actions.add_parser("create")
    create.add_argument("--kind", choices=("bug", "opt", "refactor"), required=True)
    for flag in ("scope", "control", "agent", "snapshot", "title", "description-file"):
        create.add_argument("--" + flag, required=True)
    args = parser.parse_args(argv)
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.profile or None)
    if args.action == "scan":
        try:
            result = scan(multica_api.cli, args.project)
        except SnapshotChanged:
            result = dict(status="rescan")
    else:
        try:
            result = submit(multica_api.cli, args.project, args.scope, args.control, args.agent, args.snapshot,
                            args.title, Path(args.description_file).read_text(encoding="utf-8-sig"), args.kind)
        except queue_drain.IntakeClosed:
            result = dict(status="draining")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in (None, "created") else 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
