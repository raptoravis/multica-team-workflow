import base64
import json
import unittest
from datetime import timedelta

from test_native_dispatch import FakeIO, SHA_BASE, SHA_TIP, make_config, nd, scope_digest

import feature_catalog
import instructions
import qa_paths


def path(key="opening", requirements=None):
    return dict(id=key, profile="gameplay", requires=requirements or [], focus="开档", expected="开场完整")


def catalog(paths, version=1):
    cfg = make_config()
    cfg["repository"] = qa_paths.DOKI[0]
    cfg["native_scope"] = scope_digest(cfg)
    io = FakeIO(cfg)
    io.agents[0]["instructions"] += "\n" + qa_paths.PATH_MARKER + "\n" + qa_paths.DOKI_MARKER
    feature = dict(id="gameplay-dialogue", name="对话", focus="整个旧路径", change="fix", commit=SHA_BASE)
    if paths is not None:
        feature["paths"] = paths
    index = dict(format=f"mtw-features-v{version}", scope=io.scope, repository=cfg["repository"],
                 branch="dev", head=SHA_BASE)

    def content(doc):
        return {"type": "file", "content": base64.b64encode(json.dumps(doc).encode()).decode()}

    if version == 1:
        index["categories"] = {"玩法": [feature]}
    else:
        index["parts"] = {"gameplay/part-dialogue": "玩法"}
        part = dict(format="mtw-features-part-v1", scope=io.scope, category="玩法", features=[feature])
        io.gh_responses["contents/.mtw/features/gameplay/part-dialogue.json"] = content(part)
    io.gh_responses["contents/.mtw/features/index.json"] = content(index)
    io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": SHA_TIP}}
    return io


def dispatch(io):
    return nd.NativeDispatcher(io.config, mode="qa", io=io).run()


def sessions(io):
    return [item for item in io.issues.values() if item["id"].startswith("issue-")]


class QAPathTests(unittest.TestCase):
    def test_catalog_rejects_malformed_paths(self):
        item = dict(id="test", name="test", focus="focus", change="change", commit=SHA_BASE)
        data = dict(format="mtw-features-v1", head=SHA_BASE, categories={"cat": [item]})
        for bad in ([], [path(), path()], [path("bad\nid")], [path(requirements=["arbitrary"])],
                    [path(requirements=["free_story"])], [path(requirements=["story_en", "story_zh"])],
                    [dict(path(), runner="testbot")], [dict(path(), focus="")]):
            item["paths"] = bad
            with self.assertRaises(ValueError):
                feature_catalog.validate_features(None, None, None, data)
        item["paths"] = [path()]
        self.assertEqual(feature_catalog.validate_features(None, None, None, data), (1, 1))

    def test_new_and_old_formats_and_mixed_nodes(self):
        for version in (1, 2):
            io = catalog([path(requirements=["story_en"]), path("restricted", ["ops_write"])], version)
            report = dispatch(io)
            self.assertEqual(len(sessions(io)), 1, report)
            issue = sessions(io)[0]
            self.assertEqual(qa_paths.read_marker(issue)["requires"], ["story_en"])
            self.assertNotIn("整个旧路径", issue["description"])
            self.assertIn("gameplay-dialogue/restricted", report["qa_gaps"])
            self.assertEqual(json.loads(issue["metadata"]["mtw_native_claim"])["qa_paths"], 1)
            dispatch(io)
            self.assertEqual(len(sessions(io)), 1)
        for paths in ([path()], None):
            io = catalog(paths)
            io.agents[0]["instructions"] = io.agents[0]["instructions"].split(qa_paths.PATH_MARKER)[0]
            dispatch(io)
            self.assertEqual(len(sessions(io)), int(paths is None))

    def test_paths_rotate_independently(self):
        io = catalog([path("en", ["story_en"]), path("zh", ["story_zh"])])
        dispatch(io)
        dispatch(io)
        self.assertEqual({qa_paths.read_marker(row)["id"] for row in sessions(io)}, {"zh", "en"})

    def test_defer_then_reassign_without_replaying_ticket(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        old = meta["mtw_ticket"]
        meta["mtw_result"] = old + ":wait_fixture"
        io.runs[issue["id"]][0]["status"] = "completed"
        report = dispatch(io)
        self.assertEqual(issue["status"], "todo", report)
        self.assertIsNone(issue["assignee_id"])
        self.assertEqual(meta["mtw_consumed"], old)
        self.assertNotIn("mtw:need-human", nd.issue_labels(issue))
        self.assertEqual(dispatch(io)["qa_waits"]["wait_fixture"], [issue["id"]])
        self.assertEqual(len(sessions(io)), 1)
        self.assertEqual(meta["mtw_ticket"], old)
        io.now_dt += timedelta(minutes=31)
        dispatch(io)
        self.assertEqual(issue["assignee_id"], "agent-qa")
        self.assertNotEqual(meta["mtw_ticket"], old)
        self.assertEqual(len(sessions(io)), 1)

    def test_legacy_doki_bridge_requires_matching_steps(self):
        feature = dict(id="creator-model-routing-charge-tracking", focus="1) 报价；2) 禁用默认模型")
        self.assertEqual(qa_paths.paths_for(feature, False), [None])
        quote, disabled = qa_paths.paths_for(feature, True)
        self.assertEqual(quote["requires"], [])
        self.assertIn("ops_write", disabled["requires"])
        self.assertEqual(qa_paths.paths_for(dict(feature, focus="新的场景"), True), [None])

    def test_human_and_paused_work_do_not_spawn_duplicates(self):
        for held in ("human", "dependency"):
            io = catalog([path()])
            dispatch(io)
            item, = sessions(io)
            if held == "human":
                item["labels"].append({"name": "mtw:need-human"})
                item["assignee_id"] = "lead-1"
            else:
                item["blocked_count"] = 1
            before = item["metadata"]["mtw_ticket"]
            dispatch(io)
            self.assertEqual(len(sessions(io)), 1)
            self.assertEqual(item["metadata"]["mtw_ticket"], before)

    def test_old_human_result_stays_human_and_does_not_park(self):
        io = catalog(None)
        io.agents[0]["instructions"] = io.agents[0]["instructions"].split(qa_paths.PATH_MARKER)[0]
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        io.runs[item["id"]][0]["status"] = "completed"
        dispatch(io)
        self.assertIn("mtw:need-human", nd.issue_labels(item))
        self.assertEqual(item["assignee_id"], io.config["tech_lead"])
        self.assertNotIn("mtw_qa_retry", meta)

    def test_malformed_retry_and_marker_cannot_be_dispatched(self):
        for change in ("wait", "path"):
            io = catalog([path()])
            dispatch(io)
            item, = sessions(io)
            item.update(status="todo", assignee_id=None)
            meta = item["metadata"]
            meta["mtw_consumed"] = meta["mtw_ticket"]
            io.runs[item["id"]][0]["status"] = "completed"
            if change == "wait":
                meta["mtw_qa_retry"] = '{"retry_at":0}'
            else:
                item["description"] = item["description"].replace("MTW_QA_PATH ", "MTW_QA_PATH bad")
            report = dispatch(io)
            self.assertIsNone(item["assignee_id"])
            self.assertTrue(any(row["reason"].startswith("invalid_qa_") for row in report["blocked"]))
            self.assertEqual(len(sessions(io)), 1)

    def test_backoff_bounded_and_idempotent(self):
        rec = qa_paths.retry_record(None, "wait_guard", "t", 1000)
        self.assertEqual(qa_paths.retry_record(rec, "wait_guard", "t", 2000), rec)
        for n in range(20):
            rec = qa_paths.retry_record(rec, "wait_guard", str(n), 2000)
        self.assertEqual(rec["retry_at"], 2000 + 86400)
        self.assertEqual(qa_paths.retry_record(rec, "wait_account", "other", 3000)["count"], 1)

    def test_policy_and_runtime_agree(self):
        worker = instructions.worker_template("multica-qabot-runner", "qa")
        for prompt in ("请谁做什么", "完成标准", "如何恢复", "mtw_qa_action=TICKET:CODE", qa_paths.QA_RESUME):
            self.assertIn(prompt, worker)
        for result in qa_paths.WAIT_SECONDS:
            self.assertIn(result, worker)
        self.assertIn(qa_paths.PATH_MARKER, worker.splitlines())
        scan = instructions.template("multica-scanbot-catalog")
        for requirement in qa_paths.CAPABILITIES | qa_paths.UNAVAILABLE:
            self.assertIn(requirement, scan)
        login = instructions.doki_qa_instructions(dict(repository=qa_paths.DOKI[0], branch="dev"), ".", ".")
        self.assertIn("qa.story('zh')", login)
        self.assertIn(qa_paths.DOKI_MARKER, login.splitlines())

    def test_notification_uses_only_current_ticket_and_known_actions(self):
        def hint(raw):
            return qa_paths.human_hint({"mtw_qa_action": raw}, "current")
        self.assertIn("免费恢复原图", hint("current:art"))
        self.assertIn("不要更改共享配置", hint("current:model"))
        for raw in ("stale:art", "current:unknown", "current:art\nprivate", None):
            self.assertEqual(hint(raw), hint(None))

    def test_recover_only_after_release_and_label_removal(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        ticket = meta["mtw_ticket"]
        meta.update(mtw_result=ticket + ":human", mtw_qa_action=ticket + ":art")
        io.runs[issue["id"]][0]["status"] = "completed"
        from unittest.mock import Mock
        dispatcher = nd.NativeDispatcher(io.config, mode="qa", io=io)
        dispatcher._notify = Mock()
        dispatcher.run()
        call, = [c for c in dispatcher._notify.call_args_list if c.kwargs["event_type"] == "need_human"]
        self.assertIn("缺封面", call.kwargs["action_hint"])
        self.assertIn(qa_paths.QA_RESUME, call.kwargs["details"])
        issue.update(status="todo", assignee_id=None)
        dispatch(io)
        self.assertEqual(ticket, meta["mtw_ticket"])
        issue["labels"] = [label for label in issue["labels"] if label["name"] != "mtw:need-human"]
        dispatch(io)
        self.assertNotEqual(ticket, meta["mtw_ticket"])
        self.assertEqual(issue["assignee_id"], "agent-qa")
        self.assertEqual(len(sessions(io)), 1)
