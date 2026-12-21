"""A frozen set of managed issues, shared by the admin preview and both dispatch lanes."""
from contextlib import contextmanager
import hashlib
import json
import uuid

from native_contract import (CONTROL_LABEL, MERGE_SLOT_KEY, PR_TYPE_LABELS, WORK_WINDOW_KEY,
                             parse_work_window)
from qa_paths import valid_retry
from workflow_admin import project_issues

CLOSING_KEY = "mtw_native_drain_closing"
RESERVATION_PREFIX = "mtw_intake."
REPORT_PREFIX = "mtw_drain_report."


def split_report(window):
    """Keep resume data in the window. Reuse bounded CONTROL keys for large reports."""
    raw = json.dumps(window["report"], ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    parts = {REPORT_PREFIX + str(i // 8000): raw[i:i+8000] for i in range(0, len(raw), 8000)}
    record = dict(window, report_parts=len(parts), report_sha256=hashlib.sha256(raw.encode()).hexdigest())
    del record["report"]
    return record, parts


def saved_report(window, meta):
    if "report_parts" not in window:
        return window.get("report")
    count = window["report_parts"]
    if type(count) is not int or not 0 < count <= len(meta):
        raise ValueError("Incomplete drain report")
    parts = [meta.get(REPORT_PREFIX + str(i)) for i in range(count)]
    if not all(isinstance(p, str) and p for p in parts):
        raise ValueError("Incomplete drain report")
    raw = "".join(parts)
    if hashlib.sha256(raw.encode()).hexdigest() != window.get("report_sha256"):
        raise ValueError("Drain report changed")
    return json.loads(raw)


class IntakeClosed(ValueError):
    """A drain is intentional. Report findings on the existing issue instead."""


def intake_closed(meta):
    return CLOSING_KEY in meta or bool(current(meta))


def _check_control(api, iid, project, scope):
    from native_contract import matches_control
    item = api("issue", "get", iid)
    meta = item.get("metadata") or {}
    if (not matches_control(item, iid, project, scope) or meta.get("mtw_native_scope") != scope
            or not meta.get("mtw_dispatcher_id")):
        raise ValueError("Invalid intake CONTROL")
    if intake_closed(meta):
        raise IntakeClosed("Draining existing issues")
    return meta


@contextmanager
def reserve_intake(api, project, scope, *, require_control=True):
    """Publish intent before the final gate read. An uncertain create must be reconciled."""
    controls = [row for row in project_issues({"project": project}, api)
                if (row.get("metadata") or {}).get("mtw_dispatcher_id")
                and row["metadata"].get("mtw_native_scope") == scope]
    if not controls and not require_control:
        yield
        return
    if len(controls) != 1:
        raise ValueError("No unique CONTROL")
    iid = controls[0]["id"]
    _check_control(api, iid, project, scope)
    key = RESERVATION_PREFIX + uuid.uuid4().hex
    api("issue", "metadata", "set", iid, "--key", key, "--type", "string", "--value", scope)
    uncertain = False
    try:
        if _check_control(api, iid, project, scope).get(key) != scope:
            raise RuntimeError("Missing intake reservation")
        uncertain = True
        yield
        uncertain = False
    finally:
        if not uncertain:
            api("issue", "metadata", "delete", iid, "--key", key)


def current(meta):
    window = parse_work_window(meta.get(WORK_WINDOW_KEY))
    return window if window and window.get("mode") == "drain" else None


def intake_pending(meta):
    return any(meta.get(k) for k in ("mtw_native_qa_session", "mtw_native_ci_intake")) or any(
        k.startswith(("mtw_finding.", RESERVATION_PREFIX)) for k in meta)


def inventory(project, api):
    fields = "id,identifier,project_id,status,status_category,assignee_id,assignee_type,labels,metadata,blocked_count,updated_at"
    return {r["id"]: r for r in project_issues({"project": project}, api, fields=fields)}


def closed(row):
    return row["status"] in ("done", "cancelled") or row.get("status_category") in ("done", "closed")


def snapshot(rows, scope, control):
    ids = []
    for iid, row in rows.items():
        labels = {l["name"] for l in row.get("labels") or []}
        owner = (row.get("metadata") or {}).get("mtw_native_scope")
        if iid == control or CONTROL_LABEL in labels or closed(row):
            continue
        if ((owner == scope and labels & PR_TYPE_LABELS)
                or (not owner and "mtw:type:qa-session" in labels)):
            ids.append(iid)
    return sorted(ids)


def reason(row, excluded, now):
    labels = {l["name"] for l in row.get("labels") or []}
    if "mtw:need-human" in labels or row.get("assignee_type") == "member":
        return "need_human"
    if row["status"] == "blocked" or row.get("blocked_count"):
        return "blocked"
    if labels.intersection(excluded):
        return "excluded"
    meta = row.get("metadata") or {}
    if "mtw_qa_retry" in meta and not row.get("assignee_id"):
        try:
            retry = json.loads(meta["mtw_qa_retry"])
        except (TypeError, ValueError):
            return None  # Dispatch handles malformed retries.
        if (valid_retry(retry) and retry["ticket"] == meta.get("mtw_consumed")
                and retry["retry_at"] > now.timestamp()):
            return retry["reason"]
    return None


def progress(window, rows, meta, excluded, now, *, stalled=None, paused_lanes=(), pending_notices=()):
    remaining, deferred, missing = [], {}, []
    for iid in window["issue_ids"]:
        row = rows.get(iid)
        if not row:
            missing.append(iid)
            continue
        key = row.get("identifier") or iid
        fields = row.get("metadata") or {}
        if fields.get("mtw_native_handoff") or iid in pending_notices:
            remaining.append(key)
        elif not closed(row):
            why = reason(row, excluded, now)
            lane = "qa" if any(l["name"] == "mtw:type:qa-session" for l in row.get("labels") or []) else "dev"
            if (not why and lane in paused_lanes and not row.get("assignee_id")
                    and fields.get("mtw_ticket") == fields.get("mtw_consumed")):
                why = "lane_paused"
            if not why and stalled and iid in stalled and not row.get("assignee_id"):
                stamp, cause = stalled[iid]
                if stamp == row.get("updated_at"):
                    why = cause
            if why:
                deferred[key] = why
            else:
                remaining.append(key)
    pending = MERGE_SLOT_KEY in meta or intake_pending(meta)
    return dict(total=len(window["issue_ids"]), remaining=remaining, deferred=deferred,
                missing=missing, pending=pending, ready=not (remaining or pending or missing))
