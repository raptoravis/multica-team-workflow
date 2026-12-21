"""Exercise the production refresh against the same in-memory service as full updates."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_native as fixture
import multica_api as api
import native
import node_refresh
from installation_sets import host_name
from resources import save
import wizard


class NodeRefresh(unittest.TestCase):
    def setUp(self):
        self.install = fixture.NativeInstallation()
        self.addCleanup(self.install.doCleanups)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.install.setUp()
        self.install.team.update(set_id="default")
        self.install.args.set_id = "default"
        self.install.rows[0].update(workspace_id="ws", daemon_id="local", device_info=host_name())
        team = self.install.install()
        home = self.home = self.install.home
        self.state = native.native_state(home)
        save(home/"set.json", dict(self.install.team, hostname=host_name(), owner="owner", provisioning=False))
        save(home/"local-node-alice.json", dict(self.install.team, member="alice", agents=[], owner="owner"))
        save(home/"team.json", team)
        self.install.issues["control"]["workspace_id"] = "ws"
        self.install.calls.clear()
        self.enterContext(patch.dict(os.environ, MULTICA_DAEMON_ID="local"))
        self.enterContext(patch.object(api, "cli", self.remote))
        self.enterContext(patch.object(fixture.provision, "cli", self.remote))
        self.enterContext(patch.object(fixture.provision, "issues", api.issues))
        self.addCleanup(api.workspace_id.reset, api.workspace_id.set(None))
        self.addCleanup(api.profile.reset, api.profile.set(None))
        self.tasks = []
        self.delay = lambda: None
        self.after_write = lambda: None

    def remote(self, *args, **kw):
        self.delay()
        if args[:2] in (("project", "get"), ("agent", "tasks")):
            self.install.calls.append(args)
            return self.tasks if args[0] == "agent" else dict(id="project", workspace_id="ws")
        result = self.install.remote(*args, **kw)
        if args[:2] == ("agent", "update"):
            self.after_write()
        return result

    def stage_old(self, role="Dispatchbot"):
        node = next(n for n in self.state["agents"] if n["role"] == role)
        path = Path(node["instructions"])
        agent = next(a for a in self.install.agents if a["id"] == node["agent_id"])
        text = path.read_text(encoding="utf8")
        agent["instructions"] = text + "\nold release\n"
        path.write_text(agent["instructions"], encoding="utf8")
        return path, agent, text

    def refresh(self, roles="dispatch", apply=True):
        wizard.main(["--repo-dir", str(self.install.repo), "--state-dir", str(self.home),
                     "--non-interactive", "--reuse", "--refresh-nodes", roles] + (["--apply"] if apply else []))

    def writes(self):
        return [a for a in self.install.calls if a[1] in ("update", "create", "trigger", "delete", "archive")]

    def test_preview_apply_and_noop_keep_schedule_and_skip_unrelated_busy_node(self):
        path, agent, target = self.stage_old()
        _, other, _ = self.stage_old("Scanbot")
        other["status"] = "working"
        self.install.autos["qa-ap"]["status"] = "paused"
        before = deepcopy(self.install.autos)
        self.refresh(apply=False)
        self.assertFalse(self.writes())
        self.assertNotEqual(path.read_text(encoding="utf8"), target)
        self.refresh()
        self.refresh()
        self.assertEqual(self.writes(), [("agent", "update", "dispatch", "--instructions", target)])
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(self.install.autos, before)

    def test_lost_response_and_interrupted_local_sync_are_idempotent(self):
        path, agent, target = self.stage_old()
        def lost():
            raise RuntimeError("connection lost")
        self.after_write = lost
        with patch.object(node_refresh, "replace", side_effect=OSError("disk full")), self.assertRaises(SystemExit):
            self.refresh()
        self.assertEqual(agent["instructions"], target)
        self.assertNotEqual(path.read_text(encoding="utf8"), target)
        self.refresh()
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(len(self.writes()), 1)

    def test_busy_handoff_or_inflight_run_blocks_writes(self):
        _, agent, _ = self.stage_old()
        agent["status"] = "working"
        with self.assertRaises(SystemExit):
            self.refresh()
        agent["status"] = "idle"
        self.tasks = [dict(agent_id="dispatch", status="running")]
        with self.assertRaises(SystemExit):
            self.refresh()
        self.tasks.clear()
        self.install.issues["task"] = dict(id="task", project_id="project", status="in_progress",
                                           metadata={}, assignee_id="dispatch")
        with self.assertRaises(SystemExit):
            self.refresh()
        self.assertFalse(self.writes())

    def test_identity_and_scope_drift_are_rejected(self):
        path, agent, _ = self.stage_old()
        for record, delta in [(agent, dict(owner_id="other")), (agent, dict(runtime_id="elsewhere")),
                              (agent, dict(instructions=agent["instructions"] + "manual edit")),
                              (self.install.autos["qa-ap"], dict(assignee_id="other")),
                              (self.install.issues["control"]["metadata"], {"mtw_admin_transfer":"pending"}),
                              (self.install.issues["control"]["metadata"], {fixture.MERGE_SLOT_KEY:"pending"})]:
            with self.subTest(fields=tuple(delta)), patch.dict(record, delta), self.assertRaises(SystemExit):
                self.refresh()
        self.assertFalse(self.writes())

    def test_no_config_changes_or_unknown_roles(self):
        for args in (["--merge-policy", "auto"], ["--team"], ["--new-set"], ["--mode", "cleanup"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                wizard.main(["--reuse", "--refresh-nodes", "scan", "--state-dir", str(self.home), *args])
        with self.assertRaises(SystemExit):
            self.refresh("unknown")
        self.assertFalse(self.writes())

    def test_failure_after_first_update_retries_only_the_unfinished_node(self):
        first, agent, target = self.stage_old()
        second, other, _ = self.stage_old("Scanbot")
        def drift():
            other["status"] = "working"
        self.after_write = drift
        with self.assertRaises(SystemExit):
            self.refresh("dispatch,scan")
        self.assertEqual(first.read_text(encoding="utf8"), target)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(second.read_text(encoding="utf8"), other["instructions"])
        self.after_write = lambda: None
        other["status"] = "idle"
        self.refresh("dispatch,scan")
        self.assertEqual([c[2] for c in self.writes()], ["dispatch", "scanbot"])

    def test_readback_mismatch_does_not_record_success(self):
        path, agent, _ = self.stage_old()
        original = path.read_bytes()
        self.after_write = lambda: agent.update(instructions="concurrent edit")
        with self.assertRaises(SystemExit):
            self.refresh()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self.writes()), 1)

    def test_agent_and_workflow_switches_cannot_use_refresh(self):
        self.stage_old()
        with patch.dict(os.environ, MULTICA_AGENT_ID="worker"), self.assertRaises(SystemExit):
            self.refresh()
        self.install.member_role = "member"
        with self.assertRaises(SystemExit):
            self.refresh()
        self.assertFalse(self.writes())

    def test_refresh_cannot_restore_revoked_publisher_grant(self):
        path, agent, text = self.stage_old("Scanbot")
        self.assertIn("提交和推送选择为 `allow`", text)
        agent["instructions"] = text.replace("选择为 `allow`", "选择为 `deny`")
        path.write_text(agent["instructions"], encoding="utf8")
        with self.assertRaises(SystemExit):
            self.refresh("scan")
        self.assertFalse(self.writes())

    def test_worker_update_preserves_context_and_scheduled_pause(self):
        worker = next(a for a in self.install.agents if a["id"] == "qa")
        worker.update(workspace_id="ws", custom_args=[])
        worker["instructions"] = worker["instructions"].replace("MTW_VERIFY_MERGE allow\n", "")
        name = worker["name"]
        directory = self.install.root / "qa"
        fixture.setup.worktree(self.install.repo, directory, "HEAD")
        path = self.home / "skills" / node_refresh.local_name(name) / "SKILL.md"
        path.parent.mkdir()
        path.write_text(worker["instructions"], encoding="utf8")
        file = self.home / "local-node-alice.json"
        local = api.load(file)
        local.update(bindings={name: "runtime"}, agents=[dict(
            role="QAbot", agent_id="qa", agent_name=name, engine="codex", max_concurrent_tasks=1,
            instructions=str(path), working_directory=str(directory))])
        save(file, local)
        for rule in self.install.autos.values():
            rule["status"] = "paused"
        meta = self.install.issues["control"]["metadata"]
        meta.update(mtw_native_operator_hold="scheduled_pause", mtw_native_activation="paused")
        before = deepcopy(meta)
        self.refresh("qa")
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("finding_intake.py", worker["instructions"])
        self.assertEqual(path.read_text(encoding="utf8"), worker["instructions"])
        self.assertEqual(meta, before)
        self.assertEqual({rule["status"] for rule in self.install.autos.values()}, {"paused"})
