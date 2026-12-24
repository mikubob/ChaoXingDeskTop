"""判断题/选择题匹配容错与选中失败题目定向重试的离线回归测试。"""
import io
import json
import os
import sys
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests
from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "vendor" / "chaoxing") not in sys.path:
    sys.path.insert(0, str(ROOT / "vendor" / "chaoxing"))

from chaoxing_desktop.answers import AIClient, AnswerRouter
from chaoxing_desktop.config import Redactor, defaults, to_payload
from chaoxing_desktop.matching import match_choices
from chaoxing_desktop.question_model import QuestionModel
from chaoxing_desktop.workbench_backend import WorkbenchBackend
from chaoxing_desktop.worker import Channel, demo, real


def _json_response(body, status=200):
    resp = requests.Response()
    resp.status_code = status
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(body, ensure_ascii=False).encode("utf-8")
    resp._content_consumed = True
    return resp


def _question_record(rid, task_id, work_id, qid, stage="pending", reason="答案与当前题型或选项不符。"):
    return dict(
        id=rid,
        run_id="run-1",
        task_id=task_id,
        work_id=work_id,
        question_id=qid,
        attempt="0:1",
        title=f"题目 {qid}",
        options="A. 甲\nB. 乙",
        kind="multiple",
        stage=stage,
        source="ai" if stage == "resolved" else "",
        reason=reason,
        answer="甲" if stage == "resolved" else "",
        match_mode="letter" if stage == "resolved" else "",
        score=1.0 if stage == "resolved" else 0.0,
        answer_letters="A" if stage == "resolved" else "",
        query_attempts=0,
        candidates=0,
        requests=0,
        retries=0,
        elapsed_ms=0,
        ai_requests=1,
        ai_retries=0,
        ai_elapsed_ms=50,
        manual_elapsed_ms=0,
        total_elapsed_ms=50,
        attempts=[],
        images=[],
    )


class MatchingAndJudgementTest(unittest.TestCase):
    def setUp(self):
        self.config = to_payload(defaults())
        self.config["ai"].update(
            enabled="true",
            check_connection="false",
            retries="1",
            endpoint="https://model.invalid:8443/v1",
            key="internal-ai-key",
            model="synthetic",
            min_interval_seconds="0",
        )
        self.channel = Channel(io.StringIO(), io.StringIO(), Redactor(self.config))
        self.router = AnswerRouter(self.config, self.channel)

    def test_judgement_accepts_option_label_variants_and_rejects_contradiction(self):
        q = dict(id="1", title="党建思想判断。", type="judgement", options="A对\nB错")
        for raw, expected in [
            ("A对", "正确"),
            ("A", "正确"),
            ("A. 对", "正确"),
            ("B错", "错误"),
            ("B", "错误"),
            ("正确。", "正确"),
            ("（错误）", "错误"),
            ("√", "正确"),
            ("×", "错误"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(self.router.normalize(raw, q), expected)

        # 字母与文本矛盾（含标点与空格）必须拒绝。
        for contradictory in ("A错", "A. 错", "A 错", "(A) 错", "B对", "B. 对"):
            with self.subTest(contradictory=contradictory):
                self.assertIsNone(self.router.normalize(contradictory, q))

        # 题库返回倒序 last_result_options 时，必须按题库选项内容映射而非按页面字母猜。
        bank = SimpleNamespace(last_result_question=q["title"], last_result_options="A. 错\nB. 对")
        self.assertEqual(self.router.normalize_bank_answer("A", q, bank), "错误")

        # 选项顺序反置时必须按实际选项内容映射。
        swapped = dict(id="2", title="反序判断。", type="judgement", options="A错\nB对")
        self.assertEqual(self.router.normalize("A", swapped), "错误")
        self.assertEqual(self.router.normalize("B", swapped), "正确")

        # 无选项列表时不猜测 A/B 含义。
        no_opts = dict(id="3", title="无选项判断。", type="judgement", options="")
        self.assertIsNone(self.router.normalize("A", no_opts))

    def test_choice_matching_handles_no_space_labels_punctuation_and_semicolons(self):
        pairs = [("A", "情感需要"), ("B", "安全需要"), ("C", "角色设定；任务拆解"), ("D", "生理需要")]
        m1 = match_choices("A情感需要\nB安全需要", pairs, "multiple")
        self.assertIsNotNone(m1)
        self.assertEqual({k for k, _ in m1.pairs}, {"A", "B"})

        m2 = match_choices("A.\nC.", pairs, "multiple")
        self.assertIsNotNone(m2)
        self.assertEqual({k for k, _ in m2.pairs}, {"A", "C"})

        m_hash = match_choices("需求牵引#\n改革攻坚#", [("A", "需求牵引"), ("B", "改革攻坚")], "multiple")
        self.assertIsNotNone(m_hash)
        self.assertEqual({k for k, _ in m_hash.pairs}, {"A", "B"})

        m3 = match_choices("A. 情感需要\nC. 角色设定；任务拆解", pairs, "multiple")
        self.assertIsNotNone(m3)
        self.assertEqual({k for k, _ in m3.pairs}, {"A", "C"})

        m4 = match_choices("(B) 安全需要", pairs, "single")
        self.assertIsNotNone(m4)
        self.assertEqual([k for k, _ in m4.pairs], ["B"])

        # 选项文本本身与字母仅差大小写或标点时，formatted 文本匹配仍优先于独立字母。
        letter_text_pairs = [("A", "b"), ("B", "a")]
        m5 = match_choices("B", letter_text_pairs, "single")
        self.assertIsNotNone(m5)
        self.assertEqual((m5.pairs, m5.mode), ([("A", "b")], "formatted"))

    def test_ai_prompt_omits_judgement_ab_and_retries_multiple_with_letter_hint(self):
        ai = AIClient(self.config["ai"])
        judge = dict(id="j1", title="这是一道判断题。", type="judgement", options="A对\nB错")
        msgs = ai.messages(judge, None, False)
        self.assertNotIn("A对", msgs[-1]["content"][0]["text"])
        self.assertIn("正确", msgs[0]["content"])

        multi = dict(
            id="m1",
            title="以下哪些是提示词工程中常用的框架？",
            type="multiple",
            options="A. CRISPE框架（角色与情境）\nB. BROKE框架（背景与目标）\nC. SQL语言",
        )
        seen_prompts = []

        def fake_post(_owner, _method, _url, **kwargs):
            seen_prompts.append(kwargs["json"]["messages"])
            if len(seen_prompts) == 1:
                return _json_response({"choices": [{"message": {"content": '{"Answer":["CRISPE","BROKE"]}'}}]})
            return _json_response({"choices": [{"message": {"content": '{"Answer":["A","B"]}'}}]})

        router = AnswerRouter(self.config, self.channel, ai=ai)
        with patch("chaoxing_desktop.answers.service_request", side_effect=fake_post):
            ans = router.query(multi)
        self.assertEqual(router.choice_letters(ans, multi), "AB")
        self.assertEqual(len(seen_prompts), 2)
        feedback = " ".join(m["content"] for m in seen_prompts[1] if m["role"] == "system")
        self.assertIn("A、B、C", feedback)


class RetryQuestionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_question_model_remove_matching_keeps_other_rows_and_stats(self):
        model = QuestionModel()
        r1 = _question_record("r1", "c1:z1:p1:0", "work-1", "101", stage="pending")
        r2 = _question_record("r2", "c1:z1:p1:0", "work-1", "102", stage="resolved")
        r3 = _question_record("r3", "c1:z1:p2:1", "work-2", "201", stage="error")
        for r in (r1, r2, r3):
            self.assertTrue(model.upsert(r))
        removed = model.remove_matching(lambda row: row["task_id"] == "c1:z1:p1:0" and row["work_id"] == "work-1")
        self.assertEqual(removed, ["r1", "r2"])
        self.assertEqual([r["id"] for r in model.rows], ["r3"])
        self.assertEqual(model.row_index("r3"), 0)
        self.assertIsNone(model.row_index("r1"))
        self.assertEqual(model.stats["resolved"], 0)
        self.assertEqual(model.stats["ai_requests"], 1)

    def test_backend_retry_questions_deduplicates_confirms_and_preserves_unselected(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, CHAOXING_DESKTOP_DATA=tmp))
        backend = WorkbenchBackend(lambda *_: None)
        backend.account_store.add("13800138000", "测试账号")
        backend.demo_mode = False
        backend.config["tiku"]["submit"] = "true"
        backend.config["common"]["username"] = "13800138000"
        backend.config["common"]["password"] = "secret"
        backend.config["ai"].update(enabled="true", endpoint="https://model.invalid/v1", key="k", model="m")
        backend.course_identity = backend.identity()
        backend._task_model.reset([
            dict(id="c1:z1:p1:0", title="第1章", course="课1", courseId="c1", clazzId="z1", pointId="p1", status="pending"),
            dict(id="c1:z1:p2:1", title="第2章", course="课1", courseId="c1", clazzId="z1", pointId="p2", status="pending"),
        ])
        for rec in (
            _question_record("q1", "c1:z1:p1:0", "work-1", "101", stage="pending"),
            _question_record("q2", "c1:z1:p1:0", "work-1", "102", stage="error"),
            _question_record("q3", "c1:z1:p2:1", "work-2", "201", stage="rejected"),
        ):
            backend._question_model.upsert(rec)
            backend._attention_model.upsert("题目:" + rec["id"], dict(id=rec["id"], kind="题目", title=rec["title"],
                                                                      course="课1", status="待处理", bucket="failed",
                                                                      reason=rec["reason"], next=""))

        confirmations = []
        backend.startConfirmationRequested.connect(confirmations.append)
        started = []
        backend.controller.start = Mock(side_effect=lambda cmd: started.append(cmd))

        # 自动提交开启时先弹范围确认，不直接启动。
        backend.retryQuestions(["q1", "q2"])
        self.assertEqual(len(confirmations), 1)
        self.assertIn("2 道未通过题目", confirmations[0])
        self.assertIn("1 个章节测验", confirmations[0])
        self.assertEqual(started, [])

        # 确认后仅启动涉及 c1:z1:p1:0 / work-1 的定向重试；
        # 后台发出 tasks 前旧记录不丢失，收到 tasks 后仅移除重试目标，未选中的 q3 仍保留。
        backend.confirmStartTasks()
        self.assertEqual(len(started), 1)
        cmd = started[0]
        self.assertEqual(cmd["retry_scope"], dict(targets=[
            dict(taskId="c1:z1:p1:0", courseId="c1", clazzId="z1", pointId="p1", workIds=["work-1"])
        ]))
        self.assertEqual([r["id"] for r in backend._question_model.rows], ["q1", "q2", "q3"])
        backend.on_event(dict(type="tasks", tasks=[
            dict(id="c1:z1:p1:0", title="第1章", course="课1", courseId="c1", clazzId="z1", pointId="p1")
        ]))
        self.assertEqual([r["id"] for r in backend._question_model.rows], ["q3"])
        self.assertIn("题目:q3", backend._attention_model.indices)
        self.assertNotIn("题目:q1", backend._attention_model.indices)
        self.assertNotIn("题目:q2", backend._attention_model.indices)

    def test_worker_real_retry_scope_runs_only_target_quiz_job_and_preserves_task_id(self):
        class Result(Enum):
            SUCCESS = 0
            ERROR = 1
            NOT_OPEN = 2
            PENDING = 3

        course = dict(courseId="c1", clazzId="z1", cpi="3", title="演示课")
        points = [
            dict(id="p1", title="第1章", need_unlock=False, has_finished=False),
            dict(id="p2", title="第2章", need_unlock=False, has_finished=False),
        ]
        client = Mock()
        client.login.return_value = dict(status=True)
        client.get_course_list.return_value = [course]
        client.get_course_point.return_value = dict(hasLocked=True, points=points)
        core = SimpleNamespace(
            create_client=Mock(return_value=client),
            ChapterResult=Result,
            process_chapter=Mock(return_value=Result.SUCCESS),
            increase_learning_count_for_course=Mock(),
        )
        channel = SimpleNamespace(send=Mock(), control=None)
        cfg = to_payload(defaults())
        cfg["common"]["add_learning_count"] = True
        cmd = dict(
            action="run",
            selected=[["c1", "z1"]],
            config=cfg,
            data_dir=self.enterContext(TemporaryDirectory()),
            retry_scope=dict(targets=[
                dict(taskId="c1:z1:p2:1", courseId="c1", clazzId="z1", pointId="p2", workIds=["work-22"])
            ]),
        )
        with patch("chaoxing_desktop.worker.load_core", return_value=core):
            real(channel, cmd)

        core.process_chapter.assert_called_once()
        args, kwargs = core.process_chapter.call_args
        self.assertEqual(args[2]["id"], "p2")
        self.assertEqual(args[4], "c1:z1:p2:1")
        self.assertEqual(kwargs["allowed_work_ids"], ["work-22"])
        core.increase_learning_count_for_course.assert_not_called()

    def test_runtime_process_chapter_allowed_work_ids_matches_work_with_mid(self):
        import threading
        from chaoxing_desktop.runtime import process_chapter
        from api.base import StudyResult

        jobs = [
            dict(type="video", jobid="video-1", objectid="obj-1", name="视频"),
            dict(type="workid", jobid="work-22", mid="mid-999", name="目标测验", enc="e1"),
            dict(type="workid", jobid="work-99", mid="mid-888", name="其他测验", enc="e2"),
        ]
        client = SimpleNamespace(
            control=None,
            desktop_work_lock=threading.Lock(),
            desktop_media_context=threading.local(),
            tiku=Mock(),
            get_job_list=Mock(return_value=(jobs, {"knowledgeid": "p2"})),
            study_video=Mock(return_value=StudyResult.SUCCESS),
            study_work=Mock(return_value=StudyResult.SUCCESS),
        )
        process_chapter(
            client,
            {"courseId": "c1", "clazzId": "z1"},
            {"id": "p2", "title": "第2章", "has_finished": False},
            1.0,
            "c1:z1:p2:1",
            allowed_work_ids=["work-22"],
        )
        client.study_video.assert_not_called()
        client.study_work.assert_called_once()
        self.assertEqual(client.study_work.call_args.args[1]["jobid"], "work-22")

    def test_worker_demo_retry_scope_narrows_to_selected_task(self):
        buf = io.StringIO()
        channel = Channel(buf, io.StringIO(), lambda s: s)
        cfg = to_payload(defaults())
        cmd = dict(
            action="run",
            demo=True,
            selected=[["demo-101", "01"]],
            config=cfg,
            retry_scope=dict(targets=[
                dict(taskId="demo-101:2", courseId="demo-101", clazzId="01", pointId="2", workIds=["demo-work"])
            ]),
        )
        with patch("chaoxing_desktop.worker.controlled_wait"):
            demo(channel, cmd)
        events = [json.loads(line) for line in buf.getvalue().splitlines()]
        tasks_events = [e for e in events if e["type"] == "tasks"]
        self.assertEqual([t["id"] for t in tasks_events[0]["tasks"]], ["demo-101:2"])


if __name__ == "__main__":
    unittest.main()
