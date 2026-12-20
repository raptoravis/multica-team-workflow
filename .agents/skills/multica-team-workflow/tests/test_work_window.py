import copy
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import native_dispatch as nd
import native_health as health
import work_window as ww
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
