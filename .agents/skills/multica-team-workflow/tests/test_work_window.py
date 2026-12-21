import copy
import json
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import native_dispatch as nd
import native_health as health
import work_window as ww
import issue_intake
import queue_drain
from native_autopilots import rule_specs
from native_contract import (
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    WORK_WINDOW_MARKER,
    encode_work_window,
    parse_duration_seconds,
    parse_pause_at,
    parse_work_window,
)
from resources import save
import test_native
import test_native_dispatch as tnd


class WorkWindowParsingTests(unittest.TestCase):
    def test_drain_requires_fixed_unique_ids_and_no_deadline(self):
        for delta in ({}, {"issue_ids":"one"}, {"issue_ids":[""]}, {"issue_ids":["x","x"]},
                      {"issue_ids":[], "pause_at":"2026-12-19T04:00:00Z"}):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                parse_work_window(dict(state="armed", mode="drain", **delta))

    def test_parse_duration_seconds_valid_and_invalid(self):
        self.assertEqual(parse_duration_seconds("90m"), 5400)
        self.assertEqual(parse_duration_seconds("2h"), 7200)
        self.assertEqual(parse_duration_seconds("1.5h"), 5400)
        self.assertEqual(parse_duration_seconds("2h30m"), 9000)
        self.assertEqual(parse_duration_seconds("1d2h15m"), 86400 + 7200 + 900)
        self.assertEqual(parse_duration_seconds("2 hours"), 7200)
        for bad in ("", "120", "0m", "-2h", "30s", "0.5m", "31d", "1h2h", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_duration_seconds(bad)

    def test_parse_pause_at_time_of_day_and_iso(self):
        # 2026-12-19 09:30:00+08:00 == 2026-12-19 01:30:00Z
        now = datetime(2026, 12, 19, 1, 30, 0, tzinfo=timezone.utc)
        dt, tz, rolled = parse_pause_at("18:00", now=now)
        self.assertEqual(tz, "Asia/Shanghai")
        self.assertFalse(rolled)
        self.assertEqual(dt, datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc))

        # Earlier time-of-day rolls to next day
        dt2, _, rolled2 = parse_pause_at("09:00", now=now)
        self.assertTrue(rolled2)
        self.assertEqual(dt2, datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc))

        # Explicit naive date+time uses timezone
        dt3, _, rolled3 = parse_pause_at("2026-12-19 18:30", now=now)
        self.assertFalse(rolled3)
        self.assertEqual(dt3, datetime(2026, 12, 19, 10, 30, 0, tzinfo=timezone.utc))

        # Explicit UTC ISO
        dt4, _, _ = parse_pause_at("2026-12-19T12:00:00Z", now=now)
        self.assertEqual(dt4, datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc))

        # Past explicit datetime rejected
        with self.assertRaises(ValueError):
            parse_pause_at("2026-12-19 09:00", now=now)
        # Too far in the future rejected
        with self.assertRaises(ValueError):
            parse_pause_at("2027-02-01 18:00", now=now)
        # Invalid timezone rejected
        with self.assertRaises(ValueError):
            parse_pause_at("18:00", now=now, timezone_name="Mars/Olympus")


class NativeDispatchWorkWindowTests(unittest.TestCase):
    def make_io(self, now=None, *, with_scan=True):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=now or datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc))
        if with_scan:
            scan_spec = rule_specs(cfg)["scan"]
            io.autopilots["ap-scan"] = {
                "id": "ap-scan",
                "workspace_id": cfg["workspace"],
                "project_id": cfg["project"],
                "title": scan_spec["title"],
                "description": scan_spec["prompt"],
                "execution_mode": "run_only",
                "assignee_id": "agent-scan",
                "status": "active",
            }
            io.ap_runs["ap-scan"] = []
        return cfg, io

    def drain(self, io, *ids):
        meta = io.issues[io.config["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="armed", mode="drain", issue_ids=list(ids), timezone="UTC"))
        return meta

    def test_drain_limits_both_lanes_and_never_creates(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "old-bug", "old-qa")
        meta.pop("mtw_native_ci_heartbeat")
        for prefix in ("old", "new"):
            io.add_issue(prefix+"-bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                         metadata={"mtw_native_scope": io.scope})
            io.add_issue(prefix+"-qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        for lane in ("dev", "qa"):
            report = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
            self.assertEqual(report["dispatched"], 1)
            self.assertFalse(report["drain"]["ready"])
        self.assertEqual(io.issues["old-bug"]["assignee_id"], "agent-dev")
        self.assertEqual(io.issues["old-qa"]["assignee_id"], "agent-qa")
        for key in ("new-bug", "new-qa"):
            self.assertIsNone(io.issues[key]["assignee_id"])
        self.assertFalse(io.gh_calls)
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_drain_finishes_handoff_and_reports_without_touching_blocked_or_human(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "human", "dep", "blocked", "tested")
        io.add_issue("human", labels=("mtw:need-human", "mtw:type:qa-session"))
        io.add_issue("dep", labels=("mtw:type:qa-session",))["blocked_count"] = 1
        io.add_issue("blocked", status="blocked", labels=("mtw:type:qa-session",))
        before = {k: copy.deepcopy(io.issues[k]) for k in ("human", "dep", "blocked")}
        io.add_issue("tested", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        task = io.issues["tested"]["metadata"]
        task["mtw_result"] = task["mtw_ticket"] + ":done"
        io.runs["tested"][0]["status"] = "completed"
        io.autopilots["ap-scan"]["status"] = "paused"
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(io.issues["tested"]["status"], "done")
        self.assertEqual(meta["mtw_native_activation"], "paused")
        for key in before:
            self.assertEqual(io.issues[key], before[key])
        window = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(window["report"]["deferred"],
                         {"HUMAN":"need_human", "DEP":"blocked", "BLOCKED":"blocked"})
        self.assertEqual(set(window["paused_autopilot_ids"]), {"ap-dev", "ap-qa"})

    def test_drain_waits_for_active_run_missing_issue_merge_and_intake(self):
        for problem in ("active", "missing", "handoff", "merge", "finding"):
            with self.subTest(problem=problem):
                cfg, io = self.make_io()
                meta = self.drain(io, "last")
                if problem != "missing":
                    io.add_issue("last", status="done")
                if problem == "active":
                    io.runs["last"] = [dict(id="run", status="running")]
                if problem == "handoff":
                    io.issues["last"]["metadata"]["mtw_native_handoff"] = "pending"
                if problem == "merge":
                    meta[nd.MERGE_SLOT_KEY] = "pending"
                if problem == "finding":
                    meta["mtw_finding.abc"] = "qa"
                result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
                self.assertFalse(result["drain"]["ready"])
                self.assertNotIn("mtw_native_operator_hold", meta)

    def test_empty_drain_and_issuebot_intake(self):
        cfg, io = self.make_io()
        meta = self.drain(io)
        def submit():
            return issue_intake.create(io.cli, cfg["project"], io.scope, "mtw:[bug] test", "steps")
        self.assertEqual(submit(), dict(status="draining"))
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(submit(), dict(status="draining"))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        del meta[WORK_WINDOW_KEY]
        self.assertTrue(submit()["id"])

    def test_reopened_during_run_check_prevents_pause(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "last")
        io.add_issue("last", status="done", labels=("mtw:type:qa-session",))
        original = io.cli
        def reopen(*args, **kwargs):
            if args[:3] == ("issue", "runs", "last"):
                io.issues["last"]["status"] = "todo"
            return original(*args, **kwargs)
        with patch.object(io, "cli", side_effect=reopen):
            result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["remaining"], ["LAST"])
        self.assertNotIn("mtw_native_operator_hold", meta)

    def test_paused_worker_pool_is_reported_without_changing_issue(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "one")
        meta["mtw_dispatch_pause.agent-qa"] = "paused"
        io.add_issue("one", labels=("mtw:type:qa-session",))
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["drain"]["deferred"], {"ONE": "worker_pool_paused"})
        self.assertEqual(io.issues["one"]["status"], "todo")

    def test_drain_snapshot_scope_and_retry(self):
        cfg, io = self.make_io()
        io.add_issue("qa", labels=("mtw:type:qa-session",), metadata=dict(
            mtw_consumed="ticket", mtw_qa_retry=json.dumps(dict(
                ticket="ticket", count=1, retry_at=int(io.now().timestamp())+90, reason="wait_fixture"))))
        io.add_issue("foreign", labels=("mtw:type:bug",), metadata={"mtw_native_scope": "other"})
        io.add_issue("unmanaged", creator_type="member")
        io.add_issue("cancelled", status="cancelled", labels=("mtw:type:qa-session",))
        ids = queue_drain.snapshot(io.issues, io.scope, cfg["control_issue"])
        self.assertEqual(ids, ["qa"])
        self.drain(io, *ids)
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["drain"]["deferred"], {"QA":"wait_fixture"})
        self.assertEqual(report["exit_reason"], "work_window_paused")

    def test_drain_classifies_all_sessions_and_mixed_paused_pools(self):
        for lane in ("qa", "dev"):
            with self.subTest(lane=lane):
                cfg, io = self.make_io()
                ids = ["qa1", "qa2"]
                if lane == "dev":
                    ids.append("bug")
                    io.add_issue("bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                                 metadata={"mtw_native_scope": io.scope})
                meta = self.drain(io, *ids)
                for role in ("qa", "dev"):
                    meta["mtw_dispatch_pause.agent-" + role] = "paused"
                for iid in ("qa1", "qa2"):
                    io.add_issue(iid, labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
                if lane == "dev":
                    first = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
                    self.assertEqual(first["drain"]["remaining"], ["BUG"])
                result = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
                self.assertEqual(result["exit_reason"], "work_window_paused")
                self.assertEqual(result["drain"]["deferred"], {i.upper(): "worker_pool_paused" for i in ids})
                self.assertFalse(any(c[:2] == ("issue", "assign") for c in io.calls))

    def test_drain_respects_manual_lane_pause_and_active_run(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "old")
        io.add_issue("old", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        io.autopilots["ap-qa"]["status"] = "paused"
        io.runs["old"] = [dict(id="r", status="running")]
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["active"], ["OLD"])
        self.assertNotIn("mtw_native_operator_hold", meta)
        io.runs["old"][0]["status"] = "completed"
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(result["drain"]["deferred"], {"OLD": "lane_paused"})
        self.assertNotIn("ap-qa", result["work_window"]["paused_autopilot_ids"])

    def test_drain_rechecks_paused_workers_before_finishing(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "qa")
        key = nd.BOT_PAUSE_PREFIX + "agent-qa"
        meta[key] = "paused"
        io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        original = io.cli

        def resume(*args, **kwargs):
            if args[:3] == ("issue", "runs", "qa"):
                meta.pop(key, None)
            return original(*args, **kwargs)

        with patch.object(io, "cli", side_effect=resume):
            nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_native_operator_hold", meta)
        self.assertEqual(nd.NativeDispatcher(cfg, mode="qa", io=io).run()["dispatched"], 1)

    def test_issuebot_rereads_gate_after_registering_and_keeps_uncertain_intent(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]

        def race(*args, **kwargs):
            reply = io.cli(*args, **kwargs)
            if args[:3] == ("issue", "metadata", "set"):
                self.assertTrue(queue_drain.intake_pending(meta))
                meta[queue_drain.CLOSING_KEY] = "closing"
            return reply

        args = (cfg["project"], io.scope, "mtw:[bug] test", "details")
        self.assertEqual(issue_intake.create(race, *args), {"status": "draining"})
        self.assertFalse(queue_drain.intake_pending(meta))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        del meta[queue_drain.CLOSING_KEY]

        def lost(*cmd, **kwargs):
            if cmd[:2] == ("issue", "create"):
                self.assertTrue(queue_drain.intake_pending(meta))
                raise RuntimeError("response lost")
            return io.cli(*cmd, **kwargs)

        with self.assertRaisesRegex(RuntimeError, "response lost"):
            issue_intake.create(lost, *args)
        self.assertTrue(queue_drain.intake_pending(meta))

    def test_large_drain_splits_report_before_windows_pause(self):
        cfg, io = self.make_io()
        ids = [str(uuid.UUID(int=i)) for i in range(500)]
        meta = self.drain(io, *ids)
        for n, iid in enumerate(ids):
            io.add_issue(iid, status="blocked", labels=("mtw:type:qa-session",))["identifier"] = f"BUG-{1000+n}"
        original = io.cli

        def checked(*cmd, **kwargs):
            nd.multica_api.check_command_length(nd.multica_api.cli_command(*cmd))
            if cmd[:2] == ("autopilot", "update"):
                self.assertIn(queue_drain.REPORT_PREFIX + "0", meta)
            return original(*cmd, **kwargs)

        with patch.object(sys, "platform", "win32"), patch.object(io, "cli", side_effect=checked):
            result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        saved = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(saved["state"], "paused")
        self.assertEqual(set(saved["paused_autopilot_ids"]), {"ap-dev", "ap-qa", "ap-scan"})
        self.assertEqual(len(result["drain"]["deferred"]), 500)
        self.assertEqual(queue_drain.saved_report(saved, meta), result["drain"])
        del meta[queue_drain.REPORT_PREFIX + "0"]
        with self.assertRaisesRegex(ValueError, "Incomplete drain report"):
            queue_drain.saved_report(saved, meta)

    def test_unwritable_pause_record_cannot_leave_a_hold(self):
        cfg, io = self.make_io()
        meta = self.drain(io)
        with patch.object(nd.multica_api, "check_command_length", side_effect=ValueError("too long")):
            with self.assertRaisesRegex(ValueError, "too long"):
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_native_operator_hold", meta)
        self.assertFalse(any(c[:2] == ("autopilot", "update") for c in io.calls))

    def test_armed_future_window_allows_normal_dispatch(self):
        now = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now)
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="run_for", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        io.add_issue(
            "bug-1",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "completed")
        self.assertEqual(res["dispatched"], 1)
        self.assertEqual(res["work_window"]["state"], "armed")
        self.assertEqual(res["work_window"]["remaining_seconds"], 7200)
        self.assertFalse(res["work_window"]["expired"])
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")

    def test_expired_window_pauses_only_active_rules_and_preserves_inflight_runs(self):
        now = datetime(2026, 12, 19, 10, 0, 5, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now, with_scan=True)
        # QA was manually paused beforehand -> must NOT be recorded in paused_autopilot_ids
        io.autopilots["ap-qa"]["status"] = "paused"
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="pause_at", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        # Existing in-flight issue with active run must remain untouched
        inflight_claim = json.dumps(dict(ticket="100.n.dev.agent-dev", agent="agent-dev", role="dev", state="assigned", run_id="run-live"))
        io.add_issue(
            "bug-inflight",
            status="in_progress",
            assignee="agent-dev",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"], "mtw_native_claim": inflight_claim, "mtw_ticket": "100.n.dev.agent-dev"},
        )
        io.runs["bug-inflight"] = [{"id": "run-live", "status": "running", "agent_id": "agent-dev"}]
        # Waiting todo bug must NOT be dispatched
        io.add_issue(
            "bug-todo",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )

        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "work_window_paused")
        self.assertEqual(res["dispatched"], 0)
        # All 4 managed autopilots are now paused
        self.assertEqual({ap["status"] for ap in io.autopilots.values()}, {"paused"})
        # CONTROL records scheduled_pause hold and ONLY the previously active rules
        cmeta = io.issues[cfg["control_issue"]]["metadata"]
        self.assertEqual(cmeta["mtw_native_operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertEqual(cmeta["mtw_native_activation"], "paused")
        self.assertNotIn("mtw_native_heartbeat", cmeta)
        saved_win = parse_work_window(cmeta[WORK_WINDOW_KEY])
        self.assertEqual(saved_win["state"], "paused")
        self.assertEqual(saved_win["paused_by"], "dispatch")
        self.assertEqual(set(saved_win["paused_autopilot_ids"]), {"ap-dev", "ap-scan"})
        # In-flight issue and run are completely untouched
        self.assertEqual(io.issues["bug-inflight"]["assignee_id"], "agent-dev")
        self.assertEqual(io.issues["bug-inflight"]["metadata"]["mtw_native_claim"], inflight_claim)
        self.assertEqual(io.runs["bug-inflight"][0]["status"], "running")
        self.assertFalse(any("cancel" in " ".join(c) for c in io.calls))
        # Todo bug was not assigned
        self.assertIsNone(io.issues["bug-todo"]["assignee_id"])

    def test_malformed_work_window_fails_closed(self):
        cfg, io = self.make_io()
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = "{bad-json"
        io.add_issue(
            "bug-1",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "invalid_work_window")
        self.assertEqual(res["dispatched"], 0)
        self.assertIsNone(io.issues["bug-1"]["assignee_id"])

    def test_audit_is_read_only_even_when_window_expired(self):
        now = datetime(2026, 12, 19, 10, 5, 0, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now)
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="pause_at", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        res = nd.NativeDispatcher(cfg, mode="audit", io=io).run()
        self.assertEqual(res["exit_reason"], "audit_ok")
        self.assertTrue(res["work_window"]["expired"])
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")
        self.assertNotIn("mtw_native_operator_hold", io.issues[cfg["control_issue"]]["metadata"])


class WorkWindowManagementCLITests(unittest.TestCase):
    def test_drain_fences_intake_before_final_snapshot_and_unwinds_on_pending(self):
        case = self.fixture()
        api = self.make_api(case)
        live = case.issues["control"]["metadata"]
        next(agent for agent in case.agents if agent["id"] == "qa")["instructions"] += "\n" + ww.DRAIN_MARKER
        key = queue_drain.CLOSING_KEY
        pending = queue_drain.RESERVATION_PREFIX + "test"

        def raced(*cmd):
            if cmd[:3] == ("issue", "metadata", "set") and key in cmd:
                case.issues["late"] = dict(id="late", project_id="project", status="todo",
                                           labels=[dict(name="mtw:type:qa-session")])
            if cmd[:2] == ("issue", "list") and key in live:
                self.assertTrue(queue_drain.intake_closed(live))
            return api(*cmd)

        with patch.object(ww, "cli", side_effect=raced):
            live[pending] = "producer"
            with self.assertRaisesRegex(ValueError, "intake still pending"):
                ww.configure(case.home, drain=True, apply=True)
            self.assertNotIn(key, live)
            self.assertNotIn(WORK_WINDOW_KEY, live)
            del live[pending], case.issues["late"]
            result = ww.configure(case.home, drain=True, apply=True)
        self.assertNotIn(key, live)
        self.assertEqual(result["drain"]["remaining"], ["late"])
        self.assertEqual(parse_work_window(live[WORK_WINDOW_KEY])["issue_ids"], ["late"])

    def test_drain_preview_resume_and_retry_keep_original_snapshot(self):
        case = self.fixture()
        self.make_api(case)
        live = case.issues["control"]["metadata"]
        case.issues["first"] = dict(id="first", project_id="project", status="todo",
                                    labels=[dict(name="mtw:type:qa-session")])
        preview = ww.configure(case.home, drain=True)
        self.assertEqual(preview["drain"]["remaining"], ["first"])
        self.assertNotIn(WORK_WINDOW_KEY, live)
        with self.assertRaisesRegex(ValueError, "Upgrade drain"):
            ww.configure(case.home, drain=True, apply=True)
        for agent in case.agents:
            if agent["id"] == "qa":
                agent["instructions"] += "\n" + ww.DRAIN_MARKER
        case.autos["scan-ap"]["status"] = "paused"
        ww.configure(case.home, pause_now=True, apply=True)
        result = ww.configure(case.home, drain=True, resume=True, apply=True)
        self.assertEqual(result["work_window"]["mode"], "drain")
        self.assertEqual(set(result["resumed_here"]), {"native-ap", "qa-ap"})
        self.assertEqual(case.autos["scan-ap"]["status"], "paused")
        case.issues["later"] = dict(case.issues["first"], id="later")
        result = ww.configure(case.home, drain=True, apply=True)
        self.assertEqual(result["drain"]["remaining"], ["first"])
        self.assertEqual(ww.configure(case.home)["drain"]["total"], 1)
        with self.assertRaises(ValueError):
            ww.configure(case.home, run_for="2h", drain=True)
        ww.configure(case.home, clear=True, apply=True)
        self.assertNotIn(WORK_WINDOW_KEY, live)

    def fixture(self):
        case = test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        return case

    def make_api(self, case, runs=None):
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                rows = (runs or {}).get(a[2], [])
                return dict(runs=rows, total=len(rows))
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key") + 1], None)
                return {}
            return case.remote(*a)
        self.enterContext(patch.object(ww, "check_scope"))
        self.enterContext(patch.object(health, "check_scope"))
        self.enterContext(patch.object(ww, "cli", side_effect=api))
        self.enterContext(patch.object(health, "cli", side_effect=api))
        return api

    def test_rendered_dispatch_template_declares_work_window_marker(self):
        case = self.fixture()
        dispatch_text = case.remote("agent", "get", "dispatch")["instructions"]
        self.assertIn(WORK_WINDOW_MARKER, dispatch_text.splitlines())

    def test_preview_is_read_only_and_apply_arms_run_for_and_pause_at(self):
        case = self.fixture()
        self.make_api(case)
        now = datetime(2026, 12, 19, 1, 30, 0, tzinfo=timezone.utc)
        before_cache = (case.home / "native.json").read_bytes()
        before_meta = copy.deepcopy(case.issues["control"]["metadata"])

        preview = ww.configure(case.home, run_for="3h", apply=False, now=now)
        self.assertEqual(preview["action"], "run_for")
        self.assertEqual(preview["planned_work_window"]["pause_at"], "2026-12-19T04:30:00Z")
        self.assertEqual(preview["in_flight_policy"], ww.IN_FLIGHT_POLICY)
        self.assertEqual((case.home / "native.json").read_bytes(), before_cache)
        self.assertEqual(case.issues["control"]["metadata"], before_meta)

        applied = ww.configure(case.home, run_for="3h", apply=True, now=now)
        self.assertEqual(applied["work_window"]["state"], "armed")
        self.assertEqual(applied["work_window"]["pause_at"], "2026-12-19T04:30:00Z")
        self.assertEqual(applied["work_window"]["duration_seconds"], 10800)
        saved = parse_work_window(case.issues["control"]["metadata"][WORK_WINDOW_KEY])
        self.assertEqual(saved["pause_at"], "2026-12-19T04:30:00Z")

        # Update to --pause-at 18:00 (Asia/Shanghai -> 10:00Z)
        updated = ww.configure(case.home, pause_at="18:00", apply=True, now=now)
        self.assertFalse(updated["rolled_to_next_day"])
        self.assertEqual(updated["work_window"]["pause_at"], "2026-12-19T10:00:00Z")
        self.assertEqual(updated["work_window"]["pause_at_local"], "2026-12-19T18:00:00+08:00")

        # Health summary exposes work_window
        h = health.inspect(case.home)
        self.assertEqual(h["work_window"]["state"], "armed")
        self.assertEqual(h["work_window"]["pause_at"], "2026-12-19T10:00:00Z")

    def test_pause_now_and_resume_preserve_manual_pause_and_never_kill_runs(self):
        case = self.fixture()
        case.autos["qa-ap"]["status"] = "paused"
        self.make_api(case)
        now = datetime(2026, 12, 19, 2, 0, 0, tzinfo=timezone.utc)

        paused = ww.configure(case.home, pause_now=True, apply=True, now=now)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
        # Idempotent retry keeps paused_autopilot_ids intact
        paused_again = ww.configure(case.home, pause_now=True, apply=True, now=now + timedelta(minutes=1))
        self.assertEqual(set(paused_again["work_window"]["paused_autopilot_ids"]), {"native-ap", "scan-ap"})

        # Resume and arm a new 4h window in one command
        resumed = ww.configure(case.home, run_for="4h", resume=True, apply=True, now=now + timedelta(hours=1))
        self.assertIsNone(resumed["operator_hold"])
        self.assertEqual(set(resumed["resumed_here"]), {"native-ap", "scan-ap"})
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")
        self.assertEqual(resumed["still_paused_manual"], ["qa"])
        self.assertEqual(resumed["work_window"]["state"], "armed")
        self.assertEqual(resumed["work_window"]["pause_at"], "2026-12-19T07:00:00Z")
        self.assertNotIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_remote_dispatch_scheduled_pause_resumes_via_health_and_via_clear_then_resume(self):
        case = self.fixture()
        case.add_legacy_ci()
        case.install()
        case.autos["qa-ap"]["status"] = "paused"
        self.make_api(case)
        # Simulate native_dispatch.py pausing remotely (only CONTROL + autopilots updated, native.json untouched!)
        for ap_id in ("native-ap", "scan-ap"):
            case.autos[ap_id]["status"] = "paused"
        case.issues["control"]["metadata"]["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
        case.issues["control"]["metadata"]["mtw_native_activation"] = "paused"
        case.issues["control"]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(
                version=1,
                state="paused",
                mode="run_for",
                pause_at="2026-12-19T04:00:00Z",
                paused_at="2026-12-19T04:00:08Z",
                paused_by="dispatch",
                timezone="Asia/Shanghai",
                paused_autopilot_ids=["native-ap", "scan-ap", "ci-ap"],
            )
        )

        # Case A: clear without --resume saves paused_autopilot_ids into local cache so subsequent --resume works
        cleared = ww.configure(case.home, clear=True, apply=True)
        self.assertIsNone(cleared["work_window"])
        self.assertEqual(cleared["operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])

        # Now resume via native_health --unhold --resume --apply
        resumed = health.inspect(case.home, unhold=True, resume=True, apply=True)
        self.assertIsNone(resumed["operator_hold"])
        self.assertEqual(set(resumed["resumed_here"]), {"native-ap", "scan-ap"})
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")

        # Case B: direct native_health --unhold --resume --apply right after remote dispatch scheduled_pause
        for ap_id in ("native-ap", "scan-ap"):
            case.autos[ap_id]["status"] = "paused"
        case.issues["control"]["metadata"]["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
        case.issues["control"]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(
                version=1,
                state="paused",
                mode="pause_at",
                pause_at="2026-12-19T05:00:00Z",
                paused_at="2026-12-19T05:00:05Z",
                paused_by="dispatch",
                timezone="Asia/Shanghai",
                paused_autopilot_ids=["native-ap", "scan-ap", "ci-ap"],
            )
        )
        resumed2 = health.inspect(case.home, unhold=True, resume=True, apply=True)
        self.assertIsNone(resumed2["operator_hold"])
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])
        self.assertEqual(set(resumed2["resumed_here"]), {"native-ap", "scan-ap"})
        self.assertEqual(case.autos["ci-ap"]["status"], "paused")
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")

    def test_resume_blocked_on_quota_without_writing_work_window(self):
        case = self.fixture()
        runs = {
            "native-ap": [
                dict(
                    id="r-quota",
                    autopilot_id="native-ap",
                    created_at="2026-12-19T00:00:00Z",
                    status="failed",
                    failure_reason="usage limit exceeded",
                )
            ]
        }
        self.make_api(case, runs=runs)
        with self.assertRaisesRegex(ValueError, "quota_blocked"):
            ww.configure(case.home, run_for="2h", resume=True, apply=True)
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])

    def test_legacy_non_python_dispatch_rejected_for_scheduled_window(self):
        case = self.fixture()
        self.make_api(case)
        dispatch = next(a for a in case.agents if a["id"] == "dispatch")
        dispatch["instructions"] = "\n".join(
            line for line in dispatch["instructions"].splitlines()
            if line not in (WORK_WINDOW_MARKER, ww.PY_DISPATCH_MARKER)
        )
        with self.assertRaisesRegex(ValueError, "does not support scheduled work windows"):
            ww.configure(case.home, run_for="2h", apply=True)
        # Immediate pause still allowed even on legacy dispatch
        res = ww.configure(case.home, pause_now=True, apply=True)
        self.assertEqual(res["status"], "paused")

    def test_validation_guards_and_mutually_exclusive_flags(self):
        case = self.fixture()
        self.make_api(case)
        with self.assertRaisesRegex(ValueError, "at most one"):
            ww.configure(case.home, run_for="1h", pause_at="18:00")
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            ww.configure(case.home, pause_now=True, resume=True)

        # admin-switch blocks apply
        save(case.home / "admin-switch.json", {"phase": "releasing"})
        with self.assertRaisesRegex(ValueError, "管理员切换中"):
            ww.configure(case.home, run_for="1h", apply=True)
        (case.home / "admin-switch.json").unlink()

        # cleanup-state blocks even preview
        save(case.home / "cleanup-state.json", {"step": "rules"})
        with self.assertRaisesRegex(ValueError, "Cleanup is in progress"):
            ww.configure(case.home, run_for="1h", apply=False)
        (case.home / "cleanup-state.json").unlink()

        # wrong owner rejected
        case.user = {"id": "other-user"}
        with self.assertRaisesRegex(ValueError, "original administrator"):
            ww.configure(case.home)


if __name__ == "__main__":
    unittest.main()
