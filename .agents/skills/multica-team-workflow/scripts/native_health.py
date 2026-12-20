"""One-shot native health inspection and explicit pause protection; never a poller."""

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from multica_api import check_scope, cli, parallel_reads
from feishu_notify import FeishuNotifier
from native import native_agents, native_state
from feature_catalog import catalog_summary
from native_autopilots import DEV_INTERVAL_MINUTES, TERMINAL, execution_history, plan_rules, validate_schedule
from native_contract import (
    MERGE_SLOT_KEY,
    PROVIDER_RESULTS,
    WORK_WINDOW_KEY,
    matches_control,
    parse_work_window,
    scope_digest,
    work_window_summary,
)
from resources import save
from setup_workflow import matches_scope


DISPATCH_BACKLOG_LIMIT = 6


def quota_failure(reason):
    if not isinstance(reason, str):
        return False
    message = reason.lower().replace("_", " ").replace("-", " ")
    return any(code.replace("_", " ") in message for code in PROVIDER_RESULTS)


def run_time(row):
    # ISO strings may use different offsets or omit fractional seconds.
    value = row.get("created_at")
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp
    raise ValueError("Missing or ambiguous native Run timestamp")


def health_summary(state, plans, histories, metadata, now=None):
    now = now or datetime.now(timezone.utc)
    window = work_window_summary(metadata.get(WORK_WINDOW_KEY), now=now)
    result = dict(observed_at=now.isoformat(), operator_hold=state.get("operator_hold") or metadata.get("mtw_native_operator_hold"),
                  merge_slot_held=MERGE_SLOT_KEY in metadata, work_window=window, lanes={})
    pending = dispatch_pending = 0
    blockers = []
    if window and window.get("state") == "invalid":
        blockers.append("invalid_work_window")
    for lane, plan in plans.items():
        ap = plan["data"]["autopilot"]
        rows = histories[lane]
        ordered = sorted(rows, key=lambda row: (run_time(row), row["id"]))
        latest = ordered[-1] if ordered else None
        # Skipped/cancelled runs do not prove that a provider accepted work.
        terminal = [row for row in ordered if row["status"] in {"completed", "failed"}]
        settled = terminal[-1] if terminal else None
        outstanding = sum(row["status"] not in TERMINAL for row in rows)
        pending += outstanding
        if lane in ("dev", "qa", "ci"):
            dispatch_pending += outstanding
        heartbeat = metadata.get("mtw_native_heartbeat" if lane == "dev" else f"mtw_native_{lane}_heartbeat")
        # CONTROL survives handover. Only runs of this exact rule can establish
        # when its own heartbeats could have started.
        completed = [row for row in terminal if row["status"] == "completed"]
        last_completed = run_time(completed[-1]) if completed else None
        age = None
        if isinstance(heartbeat, str) and completed:
            try:
                stamp = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
                start = run_time(completed[0])
                if start <= stamp <= now:
                    age = (now - stamp).total_seconds()
            except (ValueError, TypeError):
                pass
        error = settled.get("failure_reason") if settled and settled["status"] == "failed" else None
        # A different failure is useful diagnostic information, not proof of quota recovery.
        if any(row["status"] == "failed" and quota_failure(row.get("failure_reason"))
               and (not last_completed or run_time(row) >= last_completed) for row in terminal):
            blockers.append("provider_quota:" + lane)
        if error and not quota_failure(error):
            blockers.append("latest_run_failed:" + lane)
        read_only = lane.startswith("general_") or (
            (lane == "scan" and state.get("scan_git_authorization", {}).get("publish") == "deny")
            or (lane == "test" and state.get("test_git_authorization", {}).get("publish") == "deny")
        )
        if ap["status"] == "active" and not completed and not lane.startswith("general_"):
            blockers.append("awaiting_completed_run:" + lane)
        stale_after = {"dev": 3 * DEV_INTERVAL_MINUTES * 60, "ci": 3600}.get(lane, 5400)
        if ap["status"] == "active" and not read_only and (age is None or age > stale_after):
            blockers.append("missing_or_stale_heartbeat:" + lane)
        result["lanes"][lane] = dict(status=ap["status"], runs=len(rows), pending_or_running=outstanding,
            latest_status=latest["status"] if latest else None, latest_error=error,
            latest_terminal_status=settled["status"] if settled else None,
            latest_run_id=latest["id"] if latest else None, heartbeat=heartbeat, heartbeat_age_seconds=age)
    if dispatch_pending > DISPATCH_BACKLOG_LIMIT:
        blockers.append("dispatch_backlog")
    result.update(pending_or_running=pending, blockers=blockers,
        status="paused" if all(p["data"]["autopilot"]["status"] == "paused" for p in plans.values()) else "degraded" if blockers or result["operator_hold"] else "active")
    return result


def quota_activation(state, plans, paused):
    """Preserve the exact set eligible for the wizard's explicit quota recovery."""
    activation = dict(state.get("activation", {}), status="quota_blocked")
    # Explicit None distinguishes manual Dev pause from old caches without this key.
    if state.get("activation", {}).get("status") != "quota_blocked":
        activation.setdefault("paused_dispatch_autopilot_id", None)
    for lane, plan in plans.items():
        if plan["id"] in paused:
            if lane == "qa":
                activation["paused_qa_autopilot_ids"] = [plan["id"]]
            else:
                key = "dispatch" if lane == "dev" else lane
                activation[f"paused_{key}_autopilot_id"] = plan["id"]
    return activation


def _window_resume_ids_and_expired(metadata, now=None):
    raw = metadata.get(WORK_WINDOW_KEY)
    if raw is None or raw == "":
        return set(), False
    window = parse_work_window(raw)
    if window["state"] == "paused":
        return set(window.get("paused_autopilot_ids") or []), True
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pause_dt = datetime.fromisoformat(window["pause_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
    return set(), pause_dt <= now_utc


def release_hold(home, state, plans, identity, resume, *, extra_resume_ids=(), now=None):
    """Keep CONTROL guarded until the last rule is confirmed and undo uncertain writes."""
    control = state["control_issue"]
    key = "mtw_native_operator_hold"
    metadata = identity()
    window_ids, clear_window = _window_resume_ids_and_expired(metadata, now=now)
    wanted = (set(state.get("pause_protection", {}).get("paused_here", [])) | window_ids | set(extra_resume_ids)) if resume else set()
    if wanted - {plan["id"] for plan in plans.values()}:
        raise ValueError("Held automation identity changed; re-inspect before resuming")
    for plan in plans.values():
        if plan["id"] in wanted:
            validate_schedule(plan["data"].get("triggers"), plan["spec"])
    hold = metadata.get(key)
    if hold and state.get("operator_hold", hold) != hold:
        raise ValueError("Operator hold changed; re-inspect before proceeding")
    attempted = []

    def set_control(field, value):
        cli("issue", "metadata", "set", control, "--key", field, "--type", "string", "--value", value)
        if identity().get(field) != value:
            raise ValueError(f"CONTROL update not confirmed: {field}")

    if wanted and not hold:
        # A previous --unhold may have cleared the guard without enabling any rule.
        hold = state.get("operator_hold") or "protection"
        state["operator_hold"] = hold
        save(home / "native.json", state)
        set_control(key, hold)

    try:
        for lane, plan in plans.items():
            if plan["id"] not in wanted:
                continue
            detail = plan_rules(home, state, state, cli)[lane]["data"]
            validate_schedule(detail.get("triggers"), plan["spec"])
            fresh = detail["autopilot"]
            if identity().get(key) != hold:
                raise ValueError("Operator hold changed during resume")
            if fresh["status"] == "paused":
                # Include the current write even if its response is lost.
                attempted.append((lane, fresh["id"]))
                cli("autopilot", "update", fresh["id"], "--status", "active")
            detail = cli("autopilot", "get", fresh["id"])
            validate_schedule(detail.get("triggers"), plan["spec"])
            current = detail["autopilot"]
            if current.get("id") != plan["id"] or current.get("status") != "active":
                raise ValueError("Autopilot resume not confirmed")
            plan["data"]["autopilot"] = current
        if wanted:
            set_control("mtw_native_activation", "awaiting_run")
        metadata = identity()
        if metadata.get(key) != hold:
            raise ValueError("Operator hold changed during resume")
        if clear_window and WORK_WINDOW_KEY in metadata:
            cli("issue", "metadata", "delete", control, "--key", WORK_WINDOW_KEY)
            metadata = identity()
            if WORK_WINDOW_KEY in metadata:
                raise ValueError("Work window removal was not confirmed")
        if key in metadata:
            cli("issue", "metadata", "delete", control, "--key", key)
            metadata = identity()
            if key in metadata:
                raise ValueError("Operator hold removal was not confirmed")
        updated = dict(state)
        updated.pop("operator_hold", None)
        if clear_window:
            updated.pop("work_window", None)
        if resume:
            updated.pop("pause_protection", None)
        if wanted:
            updated["activation"] = {"status": "awaiting_run"}
        save(home / "native.json", updated)
    except Exception as error:
        if not wanted:
            raise
        pending = []
        try:
            if not identity().get(key):
                set_control(key, hold)
        except Exception:
            pending.append(key)
        for lane, rule_id in reversed(attempted):
            try:
                fresh = plan_rules(home, state, state, cli)[lane]["data"]["autopilot"]
                identity()
                if fresh["status"] == "active":
                    cli("autopilot", "update", rule_id, "--status", "paused")
                if cli("autopilot", "get", rule_id)["autopilot"]["status"] != "paused":
                    pending.append(rule_id)
            except Exception:
                pending.append(rule_id)
        try:
            if identity().get(key) == hold:
                set_control("mtw_native_activation", "paused")
        except Exception:
            pending.append("mtw_native_activation")
        if pending:
            raise RuntimeError("Resume failed; rollback unconfirmed: " + ", ".join(pending)) from error
        raise
    return updated, metadata, [rule_id for _, rule_id in attempted]


def control_snapshot(state, owner, dispatch, scan, test, api):
    """Read each pinned identity once per check. Never reuse a snapshot across writes."""
    nodes = {"dispatch": dispatch, "scan": scan, "test": test,
             "general": next((n for n in state.get("agents", []) if n.get("role") == "Generalbot"), None)}
    rows = parallel_reads({
        role: lambda agent=n["agent_id"]: api("agent", "get", agent)
        for role, n in nodes.items() if n
    })
    for role, current in rows.items():
        n = nodes[role]
        if (current.get("id") != n["agent_id"] or current.get("name") != n["agent_name"]
                or current.get("owner_id") != owner or current.get("runtime_id") != state["bindings"][n["agent_name"]]
                or not matches_scope(state, current, role)):
            label = {"dispatch": "Dispatch", "scan": "Scanbot", "test": "Testbot", "general": "Generalbot"}[role]
            raise ValueError(f"Native {label} identity changed")
    # CONTROL is deliberately last: a hold may arrive during the parallel agent reads.
    item = api("issue", "get", state["control_issue"])
    meta = item.get("metadata") or {}
    scope = scope_digest(state)
    if (not matches_control(item, state["control_issue"], state["project"], scope)
            or meta.get("mtw_native_scope") != scope or meta.get("mtw_dispatcher_id") != dispatch["agent_id"]):
        raise ValueError("Native control identity changed")
    return meta, rows["dispatch"]


def read_histories(plans, api):
    for lane, plan in plans.items():
        if not plan["data"]:
            raise ValueError(f"Missing native automation: {lane}")
    return parallel_reads({
        lane: lambda rid=plan["id"]: execution_history(api, rid) for lane, plan in plans.items()
    })


def inspect(home, *, hold=False, protect=False, unhold=False, resume=False, apply=False, notifier=None):
    if unhold and (hold or protect):
        raise ValueError("--unhold cannot be combined with --hold or --protect")
    if resume and not unhold:
        raise ValueError("--resume requires --unhold")
    home = Path(home).expanduser().resolve()
    if apply and (home / "admin-switch.json").exists():
        raise ValueError("管理员切换中，不能修改自动化")
    if (home / "cleanup-state.json").exists():
        raise ValueError("Cleanup is in progress")
    state = native_state(home)
    check_scope(state)
    user = cli("user", "profile", "get")
    if user["id"] != state.get("owner"):
        raise ValueError("Use the original administrator's native cache and account")
    if apply:
        from workflow_admin import require_admin
        require_admin(cli("workspace", "member", "list"), user["id"])
    nodes = native_agents(state)
    node = nodes[0]
    scan = next((n for n in nodes if n.get("role") == "Scanbot"), None)
    test_node = next((n for n in nodes if n.get("role") == "Testbot"), None)

    def identity():
        return control_snapshot(state, user["id"], node, scan, test_node, cli)[0]

    metadata, dispatch = control_snapshot(state, user["id"], node, scan, test_node, cli)
    runtime_guard = "MTW_NATIVE_DISPATCH_GUARDS 1" in (dispatch.get("instructions") or "").splitlines()
    plans = plan_rules(home, state, state, cli)
    if not plans["ci"]["id"] and not state.get("ci_autopilot_id"):
        del plans["ci"]  # Older installations have no CI repair lane.
    if not scan and not plans["scan"]["id"]:
        del plans["scan"]  # Preserve read-only inspection and holds for older installations.
    if "test" in plans and not test_node and not plans["test"]["id"]:
        del plans["test"]  # Testbot is optional per installation.
    histories = read_histories(plans, cli)
    summary = health_summary(state, plans, histories, metadata)
    reasons = [b for b in summary["blockers"] if b.startswith("provider_quota:") or b == "dispatch_backlog"]
    should_pause = hold or bool(protect and reasons)
    quota = (state.get("activation", {}).get("status") == "quota_blocked"
             or any(reason.startswith("provider_quota:") for reason in reasons))
    paused_here = list(state.get("pause_protection", {}).get("paused_here", []))
    if unhold and apply:
        if resume and quota:
            raise ValueError("Installation is quota_blocked; confirm provider quota and resume via wizard --reuse --resume-native")
        if quota:
            state["activation"] = quota_activation(state, plans, paused_here)
        state, metadata, resumed = release_hold(home, state, plans, identity, resume)
        summary = health_summary(state, plans, histories, metadata)
        summary["resumed_here"] = resumed
    if scan:
        try:
            catalog = catalog_summary(state)
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
            catalog = dict(status="unverified")
        lane = summary["lanes"]["scan"]
        lane["catalog"] = catalog
        lane["publish"] = state.get("scan_git_authorization", {}).get("publish")
        if catalog["status"] != "valid" and lane["status"] == "active" and lane["publish"] != "deny":
            summary["blockers"].append("scan_catalog:" + catalog["status"])
            summary["status"] = "degraded"
    if test_node and "test" in summary["lanes"]:
        test_lane = summary["lanes"]["test"]
        test_lane["publish"] = state.get("test_git_authorization", {}).get("publish")
        test_lane["engine"] = test_node.get("engine")
        if state.get("test_playwright_setup"):
            test_lane["playwright_setup"] = state["test_playwright_setup"]
    summary.update(runtime_guard_installed=runtime_guard,
                   queue_protection="read_on_next_guarded_run" if runtime_guard else "requires_dispatch_instruction_upgrade")
    summary.update(pause_requested=should_pause, unhold_requested=unhold, resume_requested=resume, apply=apply)
    if should_pause and apply:
        identity()
        hold_value = "optimization" if hold else state.get("operator_hold") or metadata.get("mtw_native_operator_hold") or "protection"
        state["operator_hold"] = hold_value
        state["pause_protection"] = dict(observed_at=summary["observed_at"], reasons=reasons, paused_here=paused_here)
        state.pop("paused_for_update_ids", None)
        state.pop("paused_for_update", None)
        if quota:
            state["activation"] = quota_activation(state, plans, paused_here)
        save(home / "native.json", state)  # Persist intent before a request can lose its response.
        cli("issue", "metadata", "set", state["control_issue"], "--key", "mtw_native_operator_hold", "--type", "string", "--value", hold_value)
        if identity().get("mtw_native_operator_hold") != hold_value:
            raise ValueError("Operator hold was not confirmed; pause intent remains in the cache")
        for lane, plan in plans.items():
            fresh = plan_rules(home, state, state, cli)[lane]["data"]["autopilot"]
            identity()
            if fresh["status"] == "active":
                if fresh["id"] not in paused_here:
                    paused_here.append(fresh["id"])
                    if quota:
                        state["activation"] = quota_activation(state, plans, paused_here)
                    save(home / "native.json", state)
                cli("autopilot", "update", fresh["id"], "--status", "paused")
            if cli("autopilot", "get", fresh["id"])["autopilot"]["status"] != "paused":
                raise ValueError("Autopilot pause not confirmed; re-inspect before proceeding")
        cli("issue", "metadata", "set", state["control_issue"], "--key", "mtw_native_activation", "--type", "string", "--value", "paused")
        # Keep historical Run evidence; observed pause is not a new execution heartbeat.
        if not quota:
            state["activation"] = dict(state.get("activation", {}), status="paused")
        save(home / "native.json", state)
        summary["status"] = "paused"
        summary["operator_hold"] = state.get("operator_hold")
        for data in summary["lanes"].values():
            data["status"] = "paused"
        if protect and reasons and not hold:
            feishu = notifier
            if feishu is None:
                try:
                    feishu = FeishuNotifier.from_cache_dir(home, cli_fn=cli, dry_run=False)
                except Exception as exc:
                    summary["feishu_notification"] = {"status": "failed", "error": str(exc)}
                    feishu = None
            if feishu is not None:
                try:
                    targets = [x for x in (state.get("owner"), state.get("tech_lead")) if x]
                    summary["feishu_notification"] = feishu.notify(
                        event_type="system_block",
                        repository=state.get("repository", ""),
                        branch=state.get("branch", ""),
                        reason="native_health_protection_pause",
                        target_user_ids=targets,
                        fallback_user_ids=[state["tech_lead"]] if state.get("tech_lead") else (),
                        dedupe_key=f"system_block:{scope_digest(state)}:native_health_protection_pause:{','.join(sorted(reasons))}",
                        details=[
                            f"触发阻塞原因：{', '.join(reasons)}",
                            f"已暂停自动化数量：{len(paused_here)}",
                        ],
                    )
                except Exception as exc:
                    summary["feishu_notification"] = {"status": "failed", "error": str(exc)}
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--hold", action="store_true", help="Keep managed automations paused for optimization")
    parser.add_argument("--protect", action="store_true", help=f"Pause managed rules on observed quota failures or >{DISPATCH_BACKLOG_LIMIT} outstanding dispatch runs")
    parser.add_argument("--unhold", action="store_true", help="Remove operator_hold from CONTROL and local cache (keeps automations paused unless --resume is also passed)")
    parser.add_argument("--resume", action="store_true", help="With --unhold --apply, resume only rules paused by this hold when not quota_blocked")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        from contextlib import nullcontext
        from installation_lock import installation_lock
        with installation_lock(args.state_dir, "native health apply") if args.apply else nullcontext():
            print(json.dumps(inspect(args.state_dir, hold=args.hold, protect=args.protect, unhold=args.unhold, resume=args.resume, apply=args.apply), ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
