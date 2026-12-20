"""Administrator-only one-action plans. Never invoked by Generalbot or a schedule."""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from general_capacity import MARKER, PREFIX
from general_quality import labels, time_of
from installation_lock import installation_lock
from multica_api import check_scope, cli, load
from native import native_agents, native_state
from native_autopilots import TERMINAL, rule_specs, validate_schedule
from native_contract import (BOT_PAUSE_PREFIX, CONTROL_HOLDS, MERGE_SLOT_KEY, RUN_TERMINAL, WORK_WINDOW_KEY,
                             matches_control, parse_ticket, scope_digest, work_window_summary, work_item_source_valid)
from native_health import quota_failure
from resources import save
from setup_workflow import matches_scope


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def guard(state, api, now):
    owner = state["owner"]
    require(api("user", "profile", "get")["id"] == owner, "仅原安装管理员可操作")
    from workflow_admin import require_admin
    require_admin(api("workspace", "member", "list"), owner)
    node = native_agents(state)[0]
    dispatch = api("agent", "get", node["agent_id"])
    require(dispatch["id"] == node["agent_id"] == state["embedded"]["dispatcher_agent"]
            and dispatch["name"] == node["agent_name"] and dispatch["owner_id"] == owner
            and dispatch["runtime_id"] == state["bindings"][node["agent_name"]]
            and matches_scope(state, dispatch, "dispatch") and not dispatch.get("archived_at"),
            "Dispatch 身份变化")
    control = api("issue", "get", state["control_issue"])
    meta = control["metadata"]
    scope = scope_digest(state)
    require(matches_control(control, state["control_issue"], state["project"], scope)
            and control["workspace_id"] == state["workspace"] and meta.get("mtw_native_scope") == scope
            and meta.get("mtw_dispatcher_id") == dispatch["id"], "CONTROL 身份变化")
    window = work_window_summary(meta.get(WORK_WINDOW_KEY), now=now)
    require(not any(meta.get(k) for k in CONTROL_HOLDS) and not state.get("operator_hold")
            and not state.get("pending_registration") and not state.get("paused_for_update_ids")
            and state.get("activation", {}).get("status") != "quota_blocked"
            and meta.get("mtw_native_activation") not in ("paused", "quota_blocked")
            and (not window or (window["state"] == "armed" and not window.get("expired"))),
            "维护、暂停、额度保护或工作窗口不允许执行")
    return dispatch, meta


def worker_plan(state, api, meta, dispatch, args):
    require(MARKER in dispatch["instructions"].splitlines(), "请先更新管理员套件以支持临时限额")
    target = args.limit or args.restore
    workers = [(role, w) for role, pool in state["embedded"]["pools"].items()
               if role in ("dev", "qa", "review", "verify") for w in pool if target in (w["name"], w["id"])]
    require(len(workers) == 1, "需指定本套唯一执行节点名或 ID")
    role, entry = workers[0]
    aid = entry["id"]
    worker = api("agent", "get", aid)
    maximum = entry["max_concurrent_tasks"]
    require(worker["id"] == aid and aid in state[role] and worker["name"] == entry["name"]
            and worker["runtime_id"] == entry["runtime_id"] and not worker.get("archived_at")
            and worker["max_concurrent_tasks"] == maximum and matches_scope(state, worker, role)
            and "MTW_NATIVE_WORKER 1" in worker["instructions"].splitlines(), "执行节点身份或并发上限已变化")
    previous = meta.get(PREFIX + aid)
    if args.restore:
        require(previous is not None, "该节点没有临时限额")
    else:
        require(type(args.slots) is int and 0 <= args.slots <= maximum and 1 <= args.minutes <= 1440,
                "并发需在 0 至登记上限之间，有效期为 1 至 1440 分钟")
    return dict(action="restore" if args.restore else "limit", target=aid, name=entry["name"],
                maximum=maximum, slots=maximum if args.restore else args.slots,
                minutes=None if args.restore else args.minutes, previous=digest(previous),
                paused=BOT_PAUSE_PREFIX + aid in meta, runtime=entry["runtime_id"])


def bound_rule(state, api, lane, dispatcher):
    spec = rule_specs(state)[lane]
    rid = state[spec["state_key"]]
    detail = api("autopilot", "get", rid)
    rule = detail["autopilot"]
    expected = dict(id=rid, workspace_id=state["workspace"], project_id=state["project"],
                    created_by_type="member", created_by_id=state["owner"], assignee_type="agent",
                    assignee_id=dispatcher, status="active", execution_mode="run_only", title=spec["title"],
                    description=spec["prompt"])
    require(all(rule.get(k) == v for k, v in expected.items()), "规则身份变化或已暂停")
    validate_schedule(detail["triggers"], spec)
    return rule, detail["triggers"][0]["id"]


def recovery_plan(state, api, dispatch, lane, now):
    require(lane in {"dev", "qa"} and dispatch["status"] == "idle", "调度节点忙或恢复范围不符")
    require(any(rt["id"] == dispatch["runtime_id"] and rt["status"] == "online"
                for rt in api("runtime", "list")), "调度 Runtime 离线")
    rule, trigger = bound_rule(state, api, lane, dispatch["id"])
    remaining = (time_of(rule["next_run_at"]) - now).total_seconds() if rule.get("next_run_at") else 0
    require(remaining > 75, "定时巡检即将开始或时间不明，等待原规则")
    page = api("autopilot", "runs", rule["id"], "--limit", "20")
    rows = page["runs"]
    require(rows and len(rows) == min(page["total"], 20)
            and all(r["autopilot_id"] == rule["id"] and r["status"] in TERMINAL for r in rows),
            "调度仍在运行或历史不完整")
    last = max(rows, key=lambda r: time_of(r["triggered_at"]))
    require(last["status"] in ("failed", "timed_out") and last["source"] == "schedule"
            and last["trigger_id"] == trigger and not quota_failure(last.get("failure_reason")),
            "只允许恢复最近一次定时失败或超时，不能重试额度错误或手动 Run")
    return dict(action="recover", lane=lane, target=rule["id"], failed_run=last["id"],
                next_run_at=rule["next_run_at"], trigger=trigger)


def unblock_plan(state, api, item, dispatcher, evidence):
    """A completed, consumed handoff stays guarded by need-human until the last write."""
    meta, names = item["metadata"], labels(item)
    scope, tech = scope_digest(state), state["tech_lead"]
    require(item["workspace_id"] == state["workspace"] and item["project_id"] == state["project"]
            and meta.get("mtw_native_scope") == scope and item["status"] in ("in_progress", "todo", "blocked")
            and item.get("blocked_count") == 0 and not item.get("duplicate_of")
            and not names.intersection(state.get("excluded_labels", ["ai-fix"]))
            and not any(k in meta for k in ("mtw_native_handoff", "mtw_merge_request", "mtw_merged", "mtw_pr"))
            and (not item.get("assignee_id") or (item["assignee_type"] == "member" and item["assignee_id"] == tech)),
            "非当前可解阻工单，或仍有依赖、交接、PR、他人认领")
    flags = [lab["id"] for lab in item["labels"] if lab["name"] == "mtw:need-human"]
    require(len(flags) == 1 and flags[0], "需要唯一的人工介入标签")
    ticket = meta.get("mtw_ticket")
    claim = json.loads(meta.get("mtw_native_claim") or "{}")
    parts = parse_ticket(ticket)
    require(parts and ticket == meta.get("mtw_consumed") == claim.get("ticket")
            and claim.get("run_id")
            and parts["role"] == claim.get("role") and parts["agent"] == claim.get("agent"),
            "需要已消费且与原 Run 匹配的票据")
    lane = claim["role"]
    deploy = (lane == "qa" and meta.get("mtw_result") == ticket + ":awaiting_deploy"
              and meta.get("mtw_native_wait") == "deploy")
    require(deploy or meta.get("mtw_result") == ticket + ":human",
            "仅接受原单 human 或已转人工的 QA 部署等待")
    if lane == "qa":
        require(item["creator_type"] == "agent" and item["creator_id"] == dispatcher
                and "mtw:type:qa-session" in names and (item.get("description") or "").startswith(f"MTW_QA_SESSION {scope} "),
                "QA 会话来源不符")
    else:
        origin = state["embedded"]
        require(lane == "dev" and not claim.get("stage") and "mtw:type:bug" in names
                and not any(n.startswith(("mtw:review:", "mtw:verify:", "mtw:merge:")) for n in names)
                and work_item_source_valid(item, origin["qa_origin_agent_ids"], origin["issue_origin_agent_ids"],
                                           scope, state["project"], origin.get("test_origin_agent_ids", [])),
                "仅支持 QA 或开发阶段的普通 Bug")
    require(claim["agent"] in state[lane], "执行节点已移出本套")
    bound_rule(state, api, lane, dispatcher)
    runs = api("issue", "runs", item["id"])
    require(isinstance(runs, list) and runs and all(r["issue_id"] == item["id"] and r["status"] in RUN_TERMINAL for r in runs),
            "原单仍有活动或未知 Run")
    last = max(runs, key=lambda r: time_of(r["created_at"]))
    require(last["id"] == claim["run_id"] and last["agent_id"] == claim["agent"] and last["status"] == "completed",
            "最近 Run 与原人工交接不符")
    plan = dict(action="unblock", target=item["id"], identifier=item["identifier"], revision=item["revision"],
                label=flags[0], run=last["id"], lane=lane, status=item["status"], owner=item.get("assignee_id"),
                ticket=digest(ticket), evidence=evidence)
    if lane == "qa":
        plan["awaiting_deploy"] = deploy
        if "mtw_native_deploy_wait" in meta:
            plan["deploy_record"] = digest(meta["mtw_native_deploy_wait"])
    if evidence:
        comments = api("issue", "comment", "list", item["id"], "--thread", evidence, "--tail", "0")
        matches = [c for c in comments if c["id"] == evidence and c["issue_id"] == item["id"]]
        require(len(matches) == 1, "未找到指定的原单处理记录")
        comment = matches[0]
        require(comment["author_type"] in ("member", "user") and comment["author_id"] in {state["owner"], tech}
                and not comment.get("source_task_id") and time_of(comment["created_at"]) >= time_of(last["completed_at"])
                and comment["content"].strip(), "需要管理员或技术负责人在原 Run 结束后记录处理结果")
        plan["evidence_revision"] = digest([comment["revision"], comment["content"]])
    return plan


def plan(state, api, args, now):
    dispatch, meta = guard(state, api, now)
    if args.limit or args.restore:
        change = worker_plan(state, api, meta, dispatch, args)
    else:
        require(MERGE_SLOT_KEY not in meta, "在途合并票据未结清")
        if args.recover:
            change = recovery_plan(state, api, dispatch, args.recover, now)
        else:
            item = api("issue", "get", args.unblock)
            require(args.unblock in (item["id"], item["identifier"]), "工单身份不符")
            change = unblock_plan(state, api, item, dispatch["id"], args.evidence)
    return dict(change, scope=scope_digest(state), dispatcher=dispatch["id"], control=state["control_issue"])


def execute(state, api, args, approved, now):
    require(plan(state, api, args, now) == approved, "预览后状态发生变化，未执行")
    target = approved["target"]
    action = approved["action"]
    if action in ("limit", "restore"):
        key = PREFIX + target
        value = None
        if action == "limit":
            start = int(now.timestamp())
            value = json.dumps(dict(scope=approved["scope"], dispatcher=approved["dispatcher"], worker=target,
                                    start=start, until=start + args.minutes * 60, slots=args.slots), separators=(",", ":"))
            api("issue", "metadata", "set", approved["control"], "--key", key, "--type", "string", "--value", value)
        else:
            api("issue", "metadata", "delete", approved["control"], "--key", key)
        require(guard(state, api, now)[1].get(key) == value, "临时限额回读不符")
        return "confirmed"
    if action == "recover":
        api("autopilot", "trigger", target)
        runs = api("autopilot", "runs", target, "--limit", "5")["runs"]
        require(any(r["autopilot_id"] == target and r["source"] == "manual"
                    and time_of(r["triggered_at"]).timestamp() >= int(now.timestamp()) for r in runs),
                "未确认新 Run，请核对运行历史，勿重复触发")
        return "triggered"
    require(approved["evidence"], "解阻前需提供原单处理记录")
    current = approved
    for field in ("status", "owner"):
        if field == "status" and current[field] != "todo":
            api("issue", "status", target, "todo", "--no-start")
        elif field == "owner" and current[field]:
            api("issue", "assign", target, "--unassign")
        else:
            continue
        fresh = plan(state, api, args, datetime.now(timezone.utc))
        expected = dict(current, revision=fresh["revision"])
        expected[field] = "todo" if field == "status" else None
        require(fresh == expected, "工单发生变化，保留人工介入标签")
        current = fresh
    if "deploy_record" in current:
        # Reset only the timer. Dispatch still checks the workflow before issuing a fresh ticket.
        api("issue", "metadata", "delete", target, "--key", "mtw_native_deploy_wait")
        fresh = plan(state, api, args, datetime.now(timezone.utc))
        expected = dict(current, revision=fresh["revision"])
        del expected["deploy_record"]
        require(fresh == expected, "等待记录变化，保留人工介入标签")
        current = fresh
    require(plan(state, api, args, datetime.now(timezone.utc)) == current, "工单发生变化，保留人工介入标签")
    api("issue", "label", "remove", target, approved["label"])
    final = api("issue", "get", target)
    require(final["id"] == target and "mtw:need-human" not in labels(final)
            and not final.get("assignee_id") and final["status"] == "todo", "移除标签后状态变化，请核对原单与新 Run")
    return "awaiting_dispatch"


def manage(home, args, api=cli):
    home = Path(home).expanduser().resolve()
    require(not any(os.getenv(k) for k in ("MULTICA_TASK_ID", "MULTICA_AGENT_ID", "MULTICA_RUN_ID")),
            "仅限安装管理员本机终端，禁止从 Agent 或自动化调用")
    with installation_lock(home, "Generalbot admin") if args.apply else nullcontext():
        require(not any((home / name).exists() for name in ("cleanup-state.json", "admin-switch.json")),
                "安装清理或管理员切换中")
        state = native_state(home)
        require(state.get("general_enabled") and state.get("control_issue"), "请先安装 Generalbot")
        check_scope(state)
        now = datetime.now(timezone.utc)
        approved = plan(state, api, args, now)
        if not args.apply:
            issued = str(int(now.timestamp()))
            token = issued + "." + digest([issued, approved])
            return dict(plan=approved, confirm=token if not args.unblock or args.evidence else None)
        issued, _, proof = (args.confirm or "").partition(".")
        require(issued.isdecimal() and 0 <= now.timestamp() - int(issued) < 600
                and proof == digest([issued, approved]), "预览已过期或状态变化，请重新预览")
        path = home / "general-operations.json"
        require(not path.is_symlink(), "操作记录路径异常")
        ledger = load(path) if path.exists() else {}
        key = approved.get("failed_run", args.confirm)
        require(key not in ledger, "已尝试过该操作，请核对实际状态与 Run")
        record = dict(plan=approved, time=now.isoformat(), result="unconfirmed")
        ledger[key] = record
        save(path, ledger)
        record["result"] = execute(state, api, args, approved, datetime.now(timezone.utc))
        save(path, ledger)
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    actions = parser.add_mutually_exclusive_group(required=True)
    for option in ("unblock", "limit", "restore"):
        actions.add_argument("--" + option)
    actions.add_argument("--recover", choices=("dev", "qa"))
    parser.add_argument("--slots", type=int)
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--evidence", help="原单管理员或技术负责人处理记录的根评论 UUID")
    parser.add_argument("--confirm", help="本次预览校验码")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (args.evidence and not args.unblock) or (args.slots is not None and not args.limit):
        parser.error("参数与动作不匹配")
    try:
        print(json.dumps(manage(args.state_dir, args), ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, IndexError, KeyError, TypeError, OSError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
