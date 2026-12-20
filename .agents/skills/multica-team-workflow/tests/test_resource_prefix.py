import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import resource_prefix as r
from resources import save
from native_autopilots import TITLES, known_titles


class Prefix(unittest.TestCase):
    def test_all_automation_titles_have_prefix_and_accept_old_exact_ids(self):
        for lane, title in TITLES.items():
            self.assertTrue(title.startswith("mtw:"))
            self.assertIn("mtw-" + title[4:], known_titles(lane, "p"))

    def test_previous_automation_titles_remain_recognized(self):
        for lane, old in (
            ("scan", "Scanbot功能扫描自动化"),
            ("test", "Testbot测试"),
            ("test", "Testbot测试自动化"),
            ("ci", "CI失败修复自动化"),
        ):
            with self.subTest(lane=lane):
                names = known_titles(lane, "p")
                self.assertIn("mtw:" + old, names)
                self.assertIn("mtw-" + old, names)
                self.assertEqual(old in names, lane == "scan")

    def test_workflow_rename_keeps_id_and_can_resume_lost_response(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo")
            entry = dict(kind="workflow", id="wf", name="QA-Dev-Verify p", details=dict(restore="default"))
            save(home / "resources.json", dict(c, created=[entry]))
            row = dict(id="wf", owner_id="o", project_ids=["p"], name=entry["name"])
            def api(*args):
                if args[:2] == ("workflow", "list"):
                    return [row.copy()]
                self.assertEqual(args, ("workflow", "update", "wf", "--name", "mtw:QA-Dev-Verify p"))
                row["name"] = args[-1]
                raise RuntimeError("lost response")
            with patch.object(r, "cli", side_effect=api):
                r.migrate_resources(home, c)
                self.assertEqual(row["name"], entry["name"])
                with self.assertRaisesRegex(RuntimeError, "lost"):
                    r.migrate_resources(home, c, True)
                r.migrate_resources(home, c, True)
                r.migrate_resources(home, c, True)
            self.assertEqual(r.load(home / "resources.json")["created"][0]["name"], row["name"])
            self.assertFalse((home / "resource-prefix-pending.json").exists())

    def test_scope_change_is_rejected_before_remote_access(self):
        with tempfile.TemporaryDirectory() as d:
            save(Path(d) / "resources.json", dict(owner="other", created=[]))
            with patch.object(r, "cli") as api, self.assertRaises(ValueError):
                r.migrate_resources(d, dict(owner="me"), True)
            api.assert_not_called()

    def test_legacy_autopilots_are_left_for_native_autopilots_and_workflow_without_owner_id_migrates(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo")
            entries = [
                dict(kind="autopilot", id="ap", name="Native dispatch p", details=dict(assignee_id="d")),
                dict(kind="workflow", id="wf", name="QA-Dev-Verify p", details=dict(restore="default")),
            ]
            save(home / "resources.json", dict(c, created=entries))
            row = dict(id="wf", project_ids=["p"], name="QA-Dev-Verify p")
            calls = []
            def api(*args):
                calls.append(args)
                if args[:2] == ("workflow", "list"):
                    return [row.copy()]
                self.assertEqual(args, ("workflow", "update", "wf", "--name", "mtw:QA-Dev-Verify p"))
                row["name"] = args[-1]
                return row.copy()
            with patch.object(r, "cli", side_effect=api):
                r.migrate_resources(home, c, True)
            self.assertFalse(any(a[0] == "autopilot" for a in calls))
            saved = r.load(home / "resources.json")["created"]
            self.assertEqual(saved[0]["name"], "Native dispatch p")
            self.assertEqual(saved[1]["name"], "mtw:QA-Dev-Verify p")

    def test_migrate_sessions_queries_include_closed(self):
        from native_contract import scope_digest
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo", branch="dev")
            save(home / "native.json", dict(c, agents=[dict(agent_id="disp")]))
            item = dict(
                id="iss-1", project_id="p", creator_type="agent", creator_id="disp",
                title="[QA Session] 2026-12-18 login",
                metadata=dict(mtw_native_scope=scope_digest(c)),
                labels=[dict(name="mtw:type:qa-session")],
            )
            calls = []
            def api(*args):
                calls.append(args)
                if args[:2] == ("issue", "list"):
                    self.assertIn("--include-closed", args)
                    return dict(issues=[item.copy()], has_more=False)
                if args[:2] == ("issue", "get"):
                    return item.copy()
                if args[:2] == ("issue", "runs"):
                    return []
                if args[:2] == ("issue", "update"):
                    item["title"] = args[args.index("--title") + 1]
                    return item.copy()
                raise AssertionError(args)
            with patch.object(r, "cli", side_effect=api):
                r.migrate_sessions(home, c, True)
            self.assertEqual(item["title"], "mtw:[QA Session] 2026-12-18 login")


if __name__ == "__main__":
    unittest.main()
