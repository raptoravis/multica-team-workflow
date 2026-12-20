from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import finding_intake as intake
import instructions
from native_contract import control_description


def issue(iid, **kwargs):
    return dict(dict(id=iid, project_id="p", status="todo", status_category="unstarted",
                     title="保存失败", description="step", creator_type="agent", creator_id="qa"), **kwargs)


class Server:
    """Two independent client identities, sharing only server-side rows and KV."""

    def __init__(self):
        self.lock = threading.Lock()
        self.meta = dict(mtw_native_scope="s", mtw_dispatcher_id="dispatcher")
        self.rows = []
        self.calls = []
        self.create_count = 0
        self.before_set = self.before_create = None
        self.failure = None

    def client(self, agent):
        def cli(*args, stdin=None):
            if args[:3] == ("issue", "metadata", "set") and self.before_set:
                self.before_set()
            if args[:2] == ("issue", "create") and self.before_create:
                self.before_create()
            with self.lock:
                self.calls.append(args)
                if args == ("issue", "get", "ctrl"):
                    return issue("ctrl", status="cancelled", description=control_description("s"),
                                 metadata=self.meta.copy())
                if args[:3] == ("issue", "metadata", "set"):
                    self.meta[args[args.index("--key") + 1]] = args[-1]
                    return self.meta.copy()
                if args[:3] == ("issue", "metadata", "delete"):
                    del self.meta[args[-1]]
                    return self.meta.copy()
                if args[:2] == ("issue", "list"):
                    offset = int(args[args.index("--offset") + 1])
                    return dict(issues=self.rows[offset:offset + 2], has_more=offset + 2 < len(self.rows))
                if args[:2] == ("issue", "create"):
                    self.create_count += 1
                    row = issue(str(self.create_count), title=args[args.index("--title") + 1],
                                description=stdin, creator_id=agent)
                    if self.failure != "unknown":
                        self.rows.append(row)
                    if self.failure:
                        raise subprocess.TimeoutExpired("multica", 60)
                    return row
                raise AssertionError(args)
        return cli


class FindingTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]

    def publish(self, agent):
        title = "保存时白屏" if agent == "qa" else "保存后页面空白"
        return intake.submit(self.server.client(agent), "p", "s", "ctrl", agent, self.token, title, "steps")

    def test_finding_title_is_prefixed_once(self):
        for agent, kind, title in (("qa", "opt", "保存失败"), ("test", "bug", " mtw:保存失败 "),
                                   ("qa", "refactor", "mtw:[refactor] 保存失败"), ("qa", "bug", "mtw-保存失败")):
            with self.subTest(agent=agent, title=title):
                server = Server()
                intake.submit(server.client(agent), "p", "s", "ctrl", agent, self.token, title, "steps", kind)
                self.assertEqual(server.rows[0]["title"], f"mtw:[{kind}] 保存失败")

    def test_inflight_create_then_stale_snapshot_with_different_title(self):
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            self.assertTrue(release.wait(5))

        self.server.before_create = pause
        with ThreadPoolExecutor() as pool:
            first = pool.submit(self.publish, "test")
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.publish("qa")["status"], "busy")
            finally:
                release.set()
            self.assertEqual(first.result()["status"], "created")
        self.assertEqual(self.publish("qa")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        create, = [cmd for cmd in self.server.calls if cmd[1] == "create"]
        self.assertNotIn("--allow-duplicate", create)
        self.assertEqual(create[create.index("--pr-auto-complete") + 1], "off")
        self.assertEqual(create[create.index("--status") + 1], "todo")

    def test_both_clients_pass_precheck_before_either_sets_an_intent(self):
        self.server.before_set = threading.Barrier(2, timeout=5).wait
        with ThreadPoolExecutor() as pool:
            results = list(pool.map(self.publish, ("qa", "test")))
        self.assertLessEqual(self.server.create_count, 1)
        self.assertIn(results[0]["status"], ("created", "busy", "rescan"))
        self.assertIn(results[1]["status"], ("created", "busy", "rescan"))
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        self.server.before_set = None
        if not self.server.create_count:
            self.assertEqual(self.publish("qa")["status"], "created")
        self.assertEqual(self.publish("test")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)

    def test_lost_response_recovers_exact_create_or_holds(self):
        self.server.failure = "lost_response"
        self.assertEqual(self.publish("qa")["id"], "1")
        self.assertEqual(self.publish("test")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)
        self.server.failure = "unknown"
        self.token = intake.scan(self.server.client("test"), "p")["snapshot"]
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaisesRegex(RuntimeError, "Unconfirmed"):
            self.publish("test")
        result = self.publish("qa")
        self.assertEqual(result["status"], "busy")
        self.assertIn(result["keys"][0], err.getvalue())
        self.assertEqual(self.server.create_count, 2)

    def test_competing_intent_after_precheck_only_releases_own_key(self):
        key = intake.PREFIX + "concurrent"
        self.server.before_set = lambda: self.server.meta.update({key: "test"})
        self.assertEqual(self.publish("qa"), {"status": "busy", "keys": [key]})
        self.assertEqual(intake.reservations(self.server.client("test"), "p", "s", "ctrl"), {key: "test"})
        self.assertEqual(self.server.create_count, 0)

    def test_unexpected_creator_keeps_reservation(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, "Unconfirmed"):
            intake.submit(self.server.client("other"), "p", "s", "ctrl", "qa", self.token, "title", "steps")
        self.assertEqual(self.publish("test")["status"], "busy")

    def test_cli_scan_and_publish_without_replaying_stale_request(self):
        common = ["--workspace", "ws", "--project", "p", "--profile", "profile"]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(output), \
                patch.object(intake.multica_api, "cli", self.server.client("qa")):
            evidence = Path(tmp) / "evidence.txt"
            evidence.write_text("复现", encoding="utf-8-sig")
            self.assertEqual(copy_context().run(intake.main, common + ["scan"]), 0)
            snapshot = json.loads(output.getvalue())["snapshot"]
            command = common + ["create", "--scope", "s", "--control", "ctrl", "--agent", "qa",
                                "--snapshot", snapshot, "--kind", "bug", "--title", "保存失败", "--description-file", str(evidence)]
            self.assertEqual(copy_context().run(intake.main, command), 0)
            self.assertEqual(copy_context().run(intake.main, command), 2)
        self.assertEqual(self.server.create_count, 1)
        self.assertTrue(self.server.rows[0]["description"].startswith("复现\n\nMTW_FINDING "))
        self.assertEqual(self.server.rows[0]["title"], "mtw:[bug] 保存失败")
        self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["status"], "rescan")

    def test_project_pagination_and_custom_statuses(self):
        self.server.rows = [issue("d", status_category="done"), issue("c", status_category="closed"),
                            issue("b", status="blocked"), issue("x", status="custom"), issue("r", status="in_review")]
        data = intake.scan(self.server.client("test"), "p")
        self.assertEqual([r["id"] for r in data["issues"]], ["b", "x", "r"])
        queries = self.server.calls[-3:]
        self.assertEqual([q[q.index("--offset") + 1] for q in queries], ["0", "2", "4"])
        for query in queries:
            self.assertFalse(set(query) & {"--status", "--assignee", "--metadata", "--label"})
            self.assertEqual(query[query.index("--project") + 1], "p")
        self.token = data["snapshot"]
        self.server.rows[-1]["description"] = "新复现步骤"
        self.assertEqual(self.publish("test")["status"], "rescan")

    def test_moving_offset_cannot_hide_edited_issue(self):
        for totals in (False, True):
            with self.subTest(totals=totals):
                server = Server()
                server.rows = [issue(f"old-{n}") for n in range(102)]
                cli = server.client("qa")
                token = intake.scan(cli, "p")["snapshot"]
                server.rows.pop(0)
                server.rows[-1]["description"] = "unreviewed edit"
                offsets = []

                def moving(*args, **kwargs):
                    if args[:2] != ("issue", "list"):
                        return cli(*args, **kwargs)
                    offset = int(args[args.index("--offset") + 1])
                    offsets.append(offset)
                    if offsets == [0, 100]:
                        server.rows.pop(0)  # The edited row slides back to offset 99.
                    page = dict(issues=server.rows[offset:offset+100], has_more=offset+100 < len(server.rows))
                    if totals:
                        page.update(total=len(server.rows), offset=offset)
                    return page

                result = intake.submit(moving, "p", "s", "ctrl", "qa", token, "title", "steps")
                self.assertEqual(result["status"], "rescan")
                self.assertEqual(offsets, [0, 100] if totals else [0, 100, 0])
                self.assertEqual(server.create_count, 0)
                self.assertEqual(intake.reservations(cli, "p", "s", "ctrl"), {})

    def test_unstable_creation_readback_retries_inventory_only(self):
        self.server.rows = [issue("first"), issue("second")]
        cli = self.server.client("qa")
        token = intake.scan(cli, "p")["snapshot"]
        shifted = False

        def moving(*args, **kwargs):
            nonlocal shifted
            page = cli(*args, **kwargs)
            if args[:2] == ("issue", "list") and self.server.create_count:
                page["total"] = len(self.server.rows)
                if not shifted:
                    self.server.rows.pop(0)
                    shifted = True
            return page

        result = intake.submit(moving, "p", "s", "ctrl", "qa", token, "title", "steps")
        self.assertEqual(result["status"], "created")
        self.assertTrue(shifted)
        self.assertEqual(self.server.create_count, 1)
        self.assertEqual(intake.reservations(cli, "p", "s", "ctrl"), {})

    def test_concurrent_completions_do_not_invalidate_review(self):
        self.server.rows = [issue("45"), issue("46"), issue("61")]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.server.rows[0].update(status="done")
        self.server.rows[1].update(status="custom", status_category="closed")
        self.server.rows[2].update(status="in_review", status_category="started")
        self.assertEqual(self.publish("qa")["status"], "created")
        self.assertEqual(self.server.create_count, 1)

    def test_removal_cannot_mask_unreviewed_material(self):
        for change in ("new", "reopen", "title", "description"):
            with self.subTest(change=change):
                self.server.rows = [issue("45"), issue("46"), issue("47", status="done")]
                self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
                self.server.rows[0].update(status="cancelled")
                if change == "new":
                    self.server.rows.append(issue("48"))
                elif change == "reopen":
                    self.server.rows[2].update(status="todo")
                else:
                    self.server.rows[1][change] = "变更"
                self.assertEqual(self.publish("qa")["status"], "rescan")
                self.assertEqual(self.server.create_count, 0)

    def test_empty_set_requires_matching_project_and_snapshot_version(self):
        for self.token in ("0" * 64, "v2.", intake.scan(self.server.client("qa"), "other")["snapshot"]):
            self.assertEqual(self.publish("qa")["status"], "rescan")
        self.server.rows = [issue("45")]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.server.rows[0].update(status="done")
        self.assertEqual(self.publish("qa")["status"], "created")

    def test_large_snapshot_is_bounded_and_fails_closed_on_edit(self):
        self.server.rows = [issue(f"existing-{i}") for i in range(500)]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.assertLess(len(self.token), 16000)
        self.server.rows[-1]["title"] = "changed"
        self.assertEqual(self.publish("qa")["status"], "rescan")
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.assertEqual(self.publish("qa")["status"], "created")

    def test_bad_pages_and_control_fail_closed(self):
        for page in (dict(issues=[]), dict(issues=[], has_more=True),
                     dict(issues=[issue("a"), issue("a")], has_more=False),
                     dict(issues=[issue("a", project_id="other")], has_more=False)):
            with self.assertRaises(ValueError):
                intake.scan(lambda *args: page, "p")
        self.server.rows = [issue("bad", project_id="other")]
        with self.assertRaises(ValueError):
            self.publish("qa")
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        self.server.meta["mtw_admin_transfer"] = "pending"
        with self.assertRaisesRegex(ValueError, "CONTROL"):
            self.publish("test")
        self.assertEqual(self.server.create_count, 0)

    def test_both_templates_use_the_same_gate(self):
        for role in ("multica-qabot-runner", "multica-testbot-suite"):
            body = instructions.template(role)
            values = {k: k.lower() for k in instructions.TOKEN.findall(body)}
            values["NODE"] = "agent"
            rendered = instructions.render(body, values)
            self.assertIn('finding_intake.py" --workspace workspace --project project scan', rendered)
            self.assertIn('finding_intake.py" --workspace workspace --project project create', rendered)
            self.assertIn('--kind KIND --title "标题"', rendered)
            self.assertIn("--control " + ("control" if "testbot" in role else "CLAIM_CONTROL"), rendered)
            self.assertNotIn("multica issue create", rendered)
