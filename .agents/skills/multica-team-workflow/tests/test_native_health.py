import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_health as health
from native import native_state
import test_native


class NativeHealth(unittest.TestCase):
    def summary(self, statuses=("active", "active"), histories=None, metadata=None):
        plans={lane:{"data":{"autopilot":{"status":status}}} for lane,status in zip(("qa","dev"),statuses)}
        return health.health_summary({},plans,histories or {"qa":[],"dev":[]},metadata or {},datetime(2026,12,16,tzinfo=timezone.utc))

    def test_current_pause_and_failure_override_stale_active_flag(self):
        failed=dict(id="1",created_at="2026-12-15T23:00:00Z",status="failed",failure_reason="You have hit your usage limit")
        result=self.summary(("paused","paused"),{"qa":[],"dev":[failed]},dict(mtw_native_activation="active"))
        self.assertEqual(result["status"],"paused")
        self.assertIn("provider_quota:dev",result["blockers"])
        self.assertNotIn("missing_or_stale_heartbeat:dev",result["blockers"])

    def test_pending_does_not_hide_quota_but_later_success_clears_it(self):
        self.assertTrue(health.quota_failure("provider quota exhausted"))
        self.assertTrue(health.quota_failure("RESOURCE_EXHAUSTED"))
        failed=dict(id="1",created_at="2026-12-15T20:00:00Z",status="failed",failure_reason="usage limit")
        running=dict(id="2",created_at="2026-12-15T21:00:00Z",status="running")
        rows={"qa":[],"dev":[running,failed]}
        self.assertIn("provider_quota:dev",self.summary(histories=rows)["blockers"])
        for status in ('skipped','cancelled','canceled'):
            rows['dev'].append(dict(id='skip-'+status,created_at='2026-12-15T21:30:00Z',status=status))
            self.assertIn('provider_quota:dev',self.summary(histories=rows)['blockers'])
        rows["dev"].append(dict(id="3",created_at="2026-12-15T22:00:00Z",status="completed"))
        self.assertNotIn("provider_quota:dev",self.summary(histories=rows)["blockers"])

    def test_only_strictly_later_success_clears_quota_across_timezones(self):
        failure = dict(id="quota", status="failed", created_at="2026-12-15T12:00:00.500Z",
                       failure_reason="quota exhausted")
        success = dict(id="success", status="completed", created_at="2026-12-15T20:00:00+08:00")
        rows = {"dev": [success, failure], "qa": []}
        self.assertIn("provider_quota:dev", self.summary(histories=rows)["blockers"])
        success["created_at"] = "2026-12-15T20:00:00.500+08:00"
        self.assertIn("provider_quota:dev", self.summary(histories=rows)["blockers"])
        success["created_at"] = "2026-12-15T20:00:00.501+08:00"
        self.assertNotIn("provider_quota:dev", self.summary(histories=rows)["blockers"])

    def test_backlog_and_invalid_or_stale_heartbeat_are_reported(self):
        rows={"qa":[],"dev":[dict(id=str(i),created_at="2026-12-15T23:00:00Z",status="running") for i in range(7)]}
        result=self.summary(histories=rows,metadata=dict(mtw_native_heartbeat="invalid"))
        self.assertEqual(result["status"],"degraded")
        self.assertIn("dispatch_backlog",result["blockers"])
        self.assertIn("missing_or_stale_heartbeat:dev",result["blockers"])

    def test_scan_has_a_separate_heartbeat_and_does_not_inflate_dispatch_backlog(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {lane:dict(data=dict(autopilot=dict(status="active"))) for lane in ("dev", "qa", "scan")}
        runs = {
            "dev": [dict(id=f"dev-{i}", created_at=now.isoformat(), status="running") for i in range(3)]
                   + [dict(id="dev-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
            "qa": [dict(id=f"qa-{i}", created_at=now.isoformat(), status="running") for i in range(3)]
                  + [dict(id="qa-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
            "scan": [dict(id="scan", created_at=now.isoformat(), status="running"),
                     dict(id="scan-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
        }
        meta = dict(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        result = health.health_summary({}, plans, runs, meta, now)
        self.assertEqual(result["blockers"], ["missing_or_stale_heartbeat:scan"])
        denied = {"scan_git_authorization": {"publish": "deny"}}
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["blockers"], [])
        meta["mtw_native_scan_heartbeat"] = now.isoformat()
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def test_ci_has_its_own_heartbeat_and_shares_dispatch_capacity(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {k:dict(data=dict(autopilot=dict(status="active"))) for k in ("dev","qa","ci")}
        runs = {k:[dict(id=k, created_at=now.isoformat(), status="running"),
                   dict(id=k+"-done", created_at="2026-12-15T23:58:00Z", status="completed")] for k in plans}
        meta = dict(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        # One active run per Dispatch lane (total 3 <= 6) must not false-trigger backlog protection.
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"],
                         ["missing_or_stale_heartbeat:ci"])
        runs["dev"].extend(dict(id=f"dev-extra-{i}", created_at=now.isoformat(), status="running") for i in range(4))
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"],
                         ["missing_or_stale_heartbeat:ci", "dispatch_backlog"])
        meta["mtw_native_ci_heartbeat"] = now.isoformat()
        runs["ci"].pop(0)
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def test_heartbeat_staleness_thresholds_match_dev_5m_and_ci_20m_schedules(self):
        now = datetime(2026, 12, 16, 1, 0, 0, tzinfo=timezone.utc)
        plans = {k: dict(data=dict(autopilot=dict(status="active"))) for k in ("dev", "ci")}
        runs = {k: [dict(id=k + "-done", created_at="2026-12-15T23:00:00Z", status="completed")] for k in plans}
        meta = dict(mtw_native_heartbeat="2026-12-16T00:45:01Z", mtw_native_ci_heartbeat="2026-12-16T00:00:01Z")
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"], [])
        stale = dict(mtw_native_heartbeat="2026-12-16T00:44:59Z", mtw_native_ci_heartbeat="2026-12-15T23:59:59Z")
        self.assertEqual(set(health.health_summary({}, plans, runs, stale, now)["blockers"]),
                         {"missing_or_stale_heartbeat:dev", "missing_or_stale_heartbeat:ci"})

    def test_new_rules_cannot_reuse_heartbeats_from_previous_admin(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {lane:dict(data=dict(autopilot=dict(id="new-"+lane, status="active")))
                 for lane in ("dev", "qa", "scan")}
        runs = {lane:[] for lane in plans}
        meta = dict.fromkeys(("mtw_native_heartbeat", "mtw_native_qa_heartbeat", "mtw_native_scan_heartbeat"),
                             "2026-12-15T23:58:00Z")
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "degraded")
        for lane in plans:
            runs[lane].append(dict(id=lane, created_at="2026-12-15T23:59:00Z", status="completed"))
        summary = health.health_summary({}, plans, runs, meta, now)
        self.assertEqual(set(summary["blockers"]), {"missing_or_stale_heartbeat:"+lane for lane in plans})
        meta.update(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        denied = {"scan_git_authorization": {"publish": "deny"}}
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["status"], "active")
        runs["scan"].clear()
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["status"], "degraded")
        meta["mtw_native_scan_heartbeat"] = now.isoformat()
        runs["scan"].append(dict(id="new", created_at=now.isoformat(), status="completed"))
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def fixture(self):
        case=test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        return case

    def test_hold_only_pauses_and_persists_with_no_fake_heartbeat(self):
        case=self.fixture()
        before=copy.deepcopy(case.issues['control']['metadata'])
        agents=copy.deepcopy(case.agents)
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            preview=health.inspect(case.home,hold=True)
            self.assertTrue(preview['pause_requested'])
            self.assertNotIn('operator_hold',native_state(case.home))
            result=health.inspect(case.home,hold=True,apply=True)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(native_state(case.home)['operator_hold'],'optimization')
        self.assertEqual(case.issues['control']['metadata']['mtw_native_operator_hold'],'optimization')
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
        self.assertEqual(case.agents,agents)
        self.assertEqual(case.issues['control']['metadata'],dict(before,mtw_native_operator_hold='optimization',mtw_native_activation='paused'))

    def test_retired_ci_does_not_require_a_separate_run(self):
        case = self.fixture()
        case.add_legacy_ci()
        case.install()
        def api(*a):
            if a[:2] == ("autopilot","runs"):
                return dict(runs=[],total=0)
            return case.remote(*a)
        with patch.object(health, "check_scope"),patch.object(health, "cli", side_effect=api):
            self.assertEqual(set(health.inspect(case.home)["lanes"]), {"dev","qa","scan"})

    def test_protect_without_quota_or_backlog_does_not_pause_or_change_cache(self):
        case=self.fixture()
        before=(case.home/'native.json').read_bytes()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            result=health.inspect(case.home,protect=True,apply=True)
        self.assertFalse(result['pause_requested'])
        self.assertEqual((case.home/'native.json').read_bytes(),before)
        self.assertEqual({x['status'] for x in case.autos.values()},{'active'})

    def test_quota_protection_pauses_both_without_resuming_existing_manual_pause(self):
        case=self.fixture()
        case.autos['qa-ap']['status']='paused'
        def api(*a):
            if a[:2]==('autopilot','runs'):
                return {'runs':[dict(id='run-'+a[2],autopilot_id=a[2],created_at='2026-12-16T00:00:00Z',status='failed',failure_reason='usage limit')],'total':1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            result=health.inspect(case.home,protect=True,apply=True)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(native_state(case.home)['pause_protection']['paused_here'],['native-ap', 'scan-ap'])
        self.assertEqual(native_state(case.home)['activation']['paused_scan_autopilot_id'], 'scan-ap')
        self.assertNotIn('paused_ci_autopilot_id', native_state(case.home)['activation'])
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})

    def test_hold_is_remote_before_first_pause_even_when_response_is_lost(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            result=case.remote(*a)
            if a[:2]==('autopilot','update') and '--status' in a:
                self.assertEqual(case.issues['control']['metadata']['mtw_native_operator_hold'],'optimization')
                raise RuntimeError('pause response lost')
            return result
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(RuntimeError,'response lost'):
                health.inspect(case.home,hold=True,apply=True)
        self.assertEqual(native_state(case.home)['operator_hold'],'optimization')
        self.assertNotIn('mtw_native_heartbeat',case.issues['control']['metadata'])

    def test_protection_overrides_interrupted_update_resume_intent(self):
        case=self.fixture()
        state=native_state(case.home)
        state['paused_for_update_ids']=['native-ap','qa-ap']
        from resources import save
        save(case.home/'native.json',state)
        def api(*a):
            if a[:2]==('autopilot','runs'):
                return {'runs':[dict(id='run-'+a[2],autopilot_id=a[2],created_at='2026-12-16T00:00:00Z',status='failed',failure_reason='usage limit')],'total':1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            health.inspect(case.home,protect=True,apply=True)
        self.assertEqual(native_state(case.home)['activation']['status'],'quota_blocked')
        self.assertEqual(native_state(case.home)['operator_hold'],'protection')
        self.assertNotIn('paused_for_update_ids',native_state(case.home))
        case.install()
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})

    def test_incomplete_history_or_changed_identity_prevents_protection_write(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(ValueError,'Incomplete'):
                health.inspect(case.home,hold=True,apply=True)
        self.assertEqual({x['status'] for x in case.autos.values()},{'active'})
        next(a for a in case.agents if a["id"] == "dispatch")['owner_id']='other'
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(ValueError,'identity changed'):
                health.inspect(case.home,hold=True,apply=True)

    def recovery_api(self, case, runs=None):
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                rows = (runs or {}).get(a[2], [])
                return dict(runs=rows, total=len(rows))
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key")+1], None)
                return {}
            return case.remote(*a)
        self.enterContext(patch.object(health, "check_scope"))
        return api

    def test_resume_preserves_manual_pause_across_hold_retry_and_upgrade(self):
        case = self.fixture()
        case.autos["qa-ap"]["status"] = "paused"
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, hold=True, apply=True)
            health.inspect(case.home, hold=True, apply=True)
            case.install()
            result = health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual(set(result["resumed_here"]), {"native-ap", "scan-ap"})
            self.assertEqual(case.autos["qa-ap"]["status"], "paused")
            self.assertEqual(result["lanes"]["qa"]["status"], "paused")
            self.assertEqual(result["status"], "degraded")
            self.assertIn("awaiting_completed_run:dev", result["blockers"])
            self.assertNotIn("pause_protection", native_state(case.home))
            case.autos["native-ap"]["status"] = "paused"
            health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual(case.autos["native-ap"]["status"], "paused")

    def test_resume_requires_success_after_quota_even_if_latest_failure_changed(self):
        case = self.fixture()
        runs = {}
        with patch.object(health, "cli", side_effect=self.recovery_api(case, runs)):
            health.inspect(case.home, hold=True, apply=True)
            def run(hour, status, reason=None):
                return dict(id=str(hour), autopilot_id="qa-ap", created_at=f"2026-12-16T{hour:02d}:00:00Z",
                            status=status, failure_reason=reason)
            runs["qa-ap"] = [run(3, "failed", "network error"), run(1, "completed"), run(2, "failed", "usage limit")]
            report = health.inspect(case.home, protect=True)
            self.assertTrue(report["pause_requested"])
            self.assertEqual(report["lanes"]["qa"]["latest_error"], "network error")
            self.assertIn("provider_quota:qa", report["blockers"])
            with self.assertRaisesRegex(ValueError, "quota_blocked"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])
            self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
            runs["qa-ap"].extend([run(4, "completed"), run(5, "failed", "network error")])
            report = health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertNotIn("provider_quota:qa", report["blockers"])
            self.assertIn("latest_run_failed:qa", report["blockers"])
            self.assertEqual(set(report["resumed_here"]), set(case.autos))

    def test_resume_rejects_schedule_drift_before_enabling_any_rule(self):
        case = self.fixture()
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, hold=True, apply=True)
            original, = case.triggers["qa-ap"]
            for triggers in ([], [original, dict(original, id="extra")], [dict(original, enabled=False)],
                             [dict(original, kind="webhook")], [dict(original, timezone="UTC")],
                             [dict(original, cron_expression="* * * * *")]):
                with self.subTest(triggers=triggers):
                    case.triggers["qa-ap"] = triggers
                    case.calls.clear()
                    with self.assertRaisesRegex(ValueError, "trigger changed"):
                        health.inspect(case.home, unhold=True, resume=True, apply=True)
                    self.assertFalse(any(a[:2] == ("autopilot", "update") for a in case.calls))
                    self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_trigger_change_during_resume_rolls_back_activation(self):
        case = self.fixture()
        base = self.recovery_api(case)
        def api(*a):
            response = base(*a)
            if a[:3] == ("autopilot", "update", "qa-ap") and a[-1] == "active":
                case.triggers["qa-ap"][0]["enabled"] = False
            return response
        with patch.object(health, "cli", side_effect=api):
            health.inspect(case.home, hold=True, apply=True)
            with self.assertRaisesRegex(ValueError, "trigger changed"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_resume_rolls_back_lost_update_and_lost_hold_deletion(self):
        case = self.fixture()
        base = self.recovery_api(case)
        meta = case.issues["control"]["metadata"]
        failure = None
        def api(*a):
            nonlocal failure
            if a[:2] == ("autopilot", "update") and a[-1] == "active":
                self.assertEqual(meta.get("mtw_native_operator_hold"), "optimization")
            result = base(*a)
            if a[:3] == failure:
                failure = None
                raise RuntimeError("response lost")
            return result
        with patch.object(health, "cli", side_effect=api):
            health.inspect(case.home, hold=True, apply=True)
            for failure in (("autopilot", "update", "qa-ap"), ("issue", "metadata", "delete")):
                with self.assertRaisesRegex(RuntimeError, "response lost"):
                    health.inspect(case.home, unhold=True, resume=True, apply=True)
                self.assertEqual({r["status"] for r in case.autos.values()}, {"paused"})
                self.assertEqual(meta["mtw_native_operator_hold"], "optimization")
                self.assertEqual(meta["mtw_native_activation"], "paused")
                self.assertEqual(native_state(case.home)["operator_hold"], "optimization")
            health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual({r["status"] for r in case.autos.values()}, {"active"})

    def test_hold_and_live_quota_both_require_explicit_wizard_recovery(self):
        case = self.fixture()
        case.autos["native-ap"]["status"] = "paused"
        runs = {}
        with patch.object(health, "cli", side_effect=self.recovery_api(case, runs)):
            health.inspect(case.home, hold=True, apply=True)
            runs["qa-ap"] = [dict(id="r", autopilot_id="qa-ap", created_at="2026-12-16T00:00:00Z",
                                  status="failed", failure_reason="usage limit")]
            with self.assertRaisesRegex(ValueError, "quota_blocked"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])
            health.inspect(case.home, hold=True, apply=True)
            self.assertEqual(native_state(case.home)["activation"]["status"], "quota_blocked")
            health.inspect(case.home, unhold=True, apply=True)
            case.args.resume_native = True
            case.install()
            self.assertEqual(case.autos["native-ap"]["status"], "paused")
            self.assertEqual(case.autos["qa-ap"]["status"], "active")

    def test_unhold_clears_hold_and_optional_resume_respects_quota_block(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            if a[:3]==('issue','metadata','delete'):
                case.issues[a[3]]['metadata'].pop(a[a.index('--key')+1], None)
                return case.issues[a[3]]['metadata']
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            health.inspect(case.home,hold=True,apply=True)
            preview=health.inspect(case.home,unhold=True,resume=True,apply=False)
            self.assertTrue(preview['unhold_requested'])
            self.assertTrue(preview['resume_requested'])
            self.assertEqual(preview['operator_hold'],'optimization')
            self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
            # --unhold --apply clears hold without auto-enabling automations.
            cleared=health.inspect(case.home,unhold=True,apply=True)
            self.assertIsNone(cleared['operator_hold'])
            self.assertNotIn('operator_hold',native_state(case.home))
            self.assertNotIn('mtw_native_operator_hold',case.issues['control']['metadata'])
            self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
            # Separate explicit resume re-establishes the guard for the recorded rules.
            resumed=health.inspect(case.home,unhold=True,resume=True,apply=True)
            self.assertIsNone(resumed['operator_hold'])
            self.assertEqual({x['status'] for x in case.autos.values()},{'active'})
            self.assertEqual(case.issues['control']['metadata']['mtw_native_activation'],'awaiting_run')
            # Refuses --resume when quota_blocked.
            state=native_state(case.home)
            state['activation']={'status':'quota_blocked'}
            from resources import save
            save(case.home/'native.json',state)
            with self.assertRaisesRegex(ValueError,'quota_blocked'):
                health.inspect(case.home,unhold=True,resume=True,apply=True)
