import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generalbot as gb
import feishu_notify
from native_autopilots import rule_specs
from native_contract import control_description
from setup_workflow import scope_marker, WORKFLOW_VERSION


NOW = datetime(2026, 12, 21, 10, 10, tzinfo=gb.CST)  # Monday
YESTERDAY = "2026-12-19T16:00:00Z"


def issue(number, *labels, status="done", when=YESTERDAY, **kwargs):
    return dict(id=str(number), identifier=f"T-{number}", title="Private title", project_id="p", workspace_id="w",
                labels=[{"name": name} for name in labels], status=status, status_category=status,
                last_activity_at=when, created_at=when, **kwargs)


class GeneralbotTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(workflow_version=WORKFLOW_VERSION, project="p", workspace="w", repository="github.com/org/repo", branch="main", owner="me",
                          control_issue="control", dev=[], review=[], qa=[], verify=[], general_enabled=True,
                          agents=[dict(role=r + "bot", agent_id=r) for r in ("Dispatch", "Scan", "General")])
        self.data = dict(issues=[], runtimes=[dict(id="rt", status="online")], agents=[], rules=dict(autopilots=[]),
                         control=dict(id="control", project_id="p", metadata={"mtw_native_qa_health": '{"qa_gap_count":2}'},
                                      description=control_description(gb.scope_digest(self.state)), status="backlog"))
        for n in self.state["agents"]:
            aid = n["agent_id"]
            self.data["agents"].append(dict(id=aid, name=aid, runtime_id="rt", status="idle",
                                            instructions=scope_marker(self.state, aid, aid.lower())))
        for lane, spec in rule_specs(self.state).items():
            if lane == "test":
                continue
            self.state[spec["state_key"]] = lane
            self.data["rules"]["autopilots"].append(dict(
                id=lane, workspace_id="w", project_id="p", created_by_id="me", description=spec["prompt"],
                title=spec["title"], assignee_type="agent", execution_mode="run_only", created_by_type="member",
                assignee_id="General" if lane.startswith("general_") else "Scan" if lane == "scan" else "Dispatch",
                status="active", last_run_status="completed", last_run_at=NOW.isoformat()))

    def test_periods_delivery_and_qa_separation(self):
        self.assertEqual(gb.period("weekly", NOW)[0].date().isoformat(), "2026-12-14")
        self.assertEqual(gb.period("weekly", NOW)[1].date().isoformat(), "2026-12-21")
        rows = [issue(1, "mtw:type:bug", "mtw:source:testbot", metadata={"mtw_pr": "7", "mtw_merged": "7:"+"e"*40}),
                issue(2, "mtw:type:qa-session"), issue(3, "mtw:type:dispatch-control"),
                issue(4, "mtw:type:bug", when="2026-12-20T16:00:00Z"),
                issue(5, "mtw:type:qa-session"), issue(6, "mtw:need-human", status="closed", when="2026-12-10T00:00:00Z")]
        rows[1]["title"] = "mtw:[QA Session] 2026-12-20 profile-page"
        rows[4]["title"] = "mtw:[qa] account-page / settings"
        rows[0]["metadata"]["mtw_candidate"] = ":".join(["1.nonce.dev.agent", "a"*40, "b"*40, "-", "-", "c"*40])
        self.data["issues"] = rows
        result = gb.report(self.state, self.data, "daily", NOW)
        self.assertEqual(result["health"]["faults"], [])
        self.assertEqual(result["counts"]["新增业务单"], 1)
        self.assertEqual(result["counts"]["testbot"], 1)
        self.assertEqual(result["counts"]["候选提交"], 1)
        self.assertEqual(result["counts"]["有合并记录"], 1)
        self.assertEqual(result["counts"]["已完成QA会话"], 2)
        self.assertEqual(result["qa_features"], ["account-page", "profile-page"])
        self.assertEqual(result["matched"], 3)
        self.assertFalse(any(result["risks"].values()))
        self.assertNotIn("Private title", str(result["summary"]))
        self.assertEqual(gb.report(self.state, self.data, "overview", NOW, "T-1")["records"][0]["pr"], "7")

    def test_risks_runtime_and_paused_rule(self):
        self.data["issues"] = [issue(1, "mtw:need-human", status="in_review", due_date="2026-12-20",
                                     blocked_count=1, when="2026-12-19T02:10:00Z"),
                               issue(2, status="todo", due_date="2026-12-21", when=NOW.isoformat())]
        self.data["runtimes"][0]["status"] = "offline"
        rules = self.data["rules"]["autopilots"]
        rules[0].update(last_run_status="failed")
        rules[1].update(status="paused", last_run_status="failed")
        self.data["control"]["metadata"]["mtw_native_health"] = json.dumps(
            {"blocked": [{"id": "1", "reason": "missing_stage_input:private_details"}]})
        result = gb.report(self.state, self.data, "patrol", NOW)
        self.assertEqual(result["records"][0]["recent_block"]["code"], "missing_stage_input")
        self.assertNotIn("private_details", str(result))
        self.assertEqual(result["matched"], 1)
        self.assertTrue(all(ids == ["T-1"] for ids in result["risks"].values()))
        self.assertEqual(len(result["health"]["faults"]), 4)

    def test_scoped_pagination_rejects_drift_and_wrong_project(self):
        pages = [dict(issues=[issue(1)], has_more=True, offset=0, total=2),
                 dict(issues=[issue(2)], has_more=False, offset=1, total=2)]

        def read(*args):
            self.assertEqual(args[:4], ("issue", "list", "--project", "p"))
            return pages[int(args[-1])]

        self.assertEqual(len(gb.project_issues(self.state, read)), 2)
        pages[1]["issues"][0]["id"] = "1"
        with self.assertRaises(ValueError):
            gb.project_issues(self.state, read)
        pages[0]["issues"][0]["project_id"] = "other"
        with self.assertRaises(ValueError):
            gb.project_issues(self.state, read)

    def test_record_permissions_are_limited_to_isolated_history(self):
        import provision
        with tempfile.TemporaryDirectory() as tmp, patch.object(provision, "platform", "win32"):
            home = Path(tmp).resolve()
            node = dict(role="Generalbot", engine="codex", instructions=str(home/"skills/general/SKILL.md"))
            expected = provision.ISSUEBOT_WINDOWS_ARGS + [
                "-c", "sandbox_workspace_write.writable_roots=" + json.dumps([(home/"general-records").as_posix()])]
            old = provision.ISSUEBOT_WINDOWS_ARGS + ["--add-dir", str(home/"general-records")]
            self.assertEqual(provision.runtime_arguments(node, dict(custom_args=old, runtime_id="rt"), "rt"), expected)
            self.assertEqual(provision.runtime_arguments(node, None, "rt"), expected)
            self.assertEqual(provision.runtime_arguments(node, dict(custom_args=expected, runtime_id="rt"), "rt"), expected)
            self.assertFalse((home/"general-records").exists())
            legacy = dict(scope=gb.scope_digest(self.state), control=self.state["control_issue"], count=1)
            (home/"general-history.json").write_text(json.dumps(legacy))
            self.assertEqual(gb.followup.read_history(home, self.state)["count"], 1)
            gb.followup.store_history(home, self.state, dict(count=2))
            self.assertEqual(gb.followup.read_history(home, self.state)["count"], 2)
            self.assertEqual(json.loads((home/"general-history.json").read_text())["count"], 1)

    def test_missing_task_id_requires_matching_daemon_and_live_task(self):
        lane = "general_patrol"
        rule = next(r for r in self.data["rules"]["autopilots"] if r["id"] == lane)
        node = next(n for n in self.state["agents"] if n["role"] == "Generalbot")
        node["agent_name"] = "general"
        self.state["bindings"] = {"general": "rt"}
        run = dict(id="run", status="running", source="schedule", task_id="task", autopilot_id=lane)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            directory = Path(tmp).resolve()
            os.environ["MULTICA_TASK_WORK_DIR"] = str(directory)
            task = dict(id="task", status="running", workspace_id="w", agent_id="General", kind="autopilot",
                        runtime_id="rt", work_dir=str(directory), autopilot_run_id="run")
            tasks = [task]
            def api(*args):
                return {("autopilot", "get"): dict(autopilot=rule), ("autopilot", "runs"): dict(runs=[run]),
                        ("agent", "tasks"): tasks}[args[:2]]
            def reject():
                with self.assertRaises(ValueError):
                    gb.authorize(self.state, "patrol", api)
            reject()
            marker = directory / ".multica" / "daemon_task_context.json"
            marker.parent.mkdir()
            marker.write_text(json.dumps(dict(managed_by="multica-daemon-task", agent_id="General")))
            gb.authorize(self.state, "patrol", api)
            for field in task:
                with patch.dict(task, {field: "wrong"}):
                    reject()
            with patch.dict(os.environ, MULTICA_TASK_ID="wrong"):
                reject()
            with patch.dict(run, source="manual"):
                reject()
            tasks.append(dict(task))
            reject()

    def test_no_push_without_live_schedule_and_deduplicate(self):
        def api(*args):
            if args[:2] == ("autopilot", "get"):
                return dict(autopilot=next(r for r in self.data["rules"]["autopilots"] if r["id"] == args[2]))
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[dict(source="schedule", task_id="job", status="running", autopilot_id=args[2])])
            if args == ("workspace", "member", "list"):
                return []
            raise AssertionError(args)

        result = gb.report(self.state, self.data, "daily", NOW)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MULTICA_TASK_ID="chat"):
            home = Path(tmp)
            with self.assertRaises(ValueError):
                gb.notify(home, self.state, result, api, NOW)
            self.state["general_notify"] = True
            with self.assertRaises(ValueError):
                gb.notify(home, self.state, result, api, NOW)
            os.environ["MULTICA_TASK_ID"] = "job"
            self.assertEqual(gb.notify(home, self.state, gb.report(self.state, self.data, "patrol", NOW), api, NOW), "quiet")
            config = dict(enabled=True, mode="webhook", default_mentions=["all"],
                          webhook=dict(url="https://open.feishu.cn/open-apis/bot/v2/hook/fake"))
            (home / feishu_notify.FEISHU_CONFIG_FILENAME).write_text(json.dumps(config))
            with patch.object(feishu_notify, "_default_http_post", return_value=(200, {"code": 0})) as send:
                self.assertEqual(gb.notify(home, self.state, result, api, NOW), "sent")
                self.assertEqual(gb.notify(home, self.state, result, api, NOW), "skipped_dedupe")
                send.assert_called_once()
                self.assertNotIn("<at ", str(send.call_args))
                self.assertFalse((home / feishu_notify.FEISHU_STATE_FILENAME).exists())
