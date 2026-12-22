"""章节投票／问卷解析扩展与复合题（阅读理解／听力题）离线单元测试。"""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "vendor" / "chaoxing") not in sys.path:
    sys.path.insert(0, str(ROOT / "vendor" / "chaoxing"))

from api.activity import parse_questions
from api.base import Chaoxing, SessionManager, StudyResult
from api.decode import _activity_job, decode_course_card, decode_questions_info
from api.responses import PlatformResponseError
from chaoxing_desktop.answers import AIClient, AnswerRouter
from chaoxing_desktop.config import defaults, to_payload
from chaoxing_desktop.worker import Channel


def _router(ai=None):
    cfg = to_payload(defaults())
    cfg["tiku"]["submit"] = "true"
    cfg["tiku"]["cover_rate"] = "0.9"
    channel = Channel(io.StringIO(), io.StringIO(), lambda s: s)
    return AnswerRouter(cfg, channel, ai=ai)


class ActivityProtocolTest(unittest.TestCase):
    def test_parse_questions_handles_ismust_metadata_in_options_and_string_limits(self):
        payload = {
            "questioncount": 2,
            "questionlist": [
                {
                    "id": 9001,
                    "type": 0,
                    "content": "How many hours do you spend reading?",
                    "ismust": 1,
                    "options": json.dumps([
                        {"name": "A", "content": "Less than 1 hour"},
                        {"name": "B", "content": "1-3 hours"},
                        {"ismust": "1"},
                    ]),
                    "answer": [
                        {"name": "A", "content": "Less than 1 hour"},
                        {"name": "B", "content": "1-3 hours"},
                    ],
                    "answerLimitMap": None,
                    "jsonConfig": {},
                    "config": None,
                    "pageNum": 0,
                },
                {
                    "id": 9002,
                    "type": 1,
                    "content": "Which methods do you use?",
                    "ismust": None,
                    "options": json.dumps([
                        {"name": "A", "content": "Email"},
                        {"name": "B", "content": "Phone"},
                        {"name": "C", "content": "Text"},
                        {"name": "D", "content": "Letter"},
                    ]),
                    "answer": [
                        {"name": "A", "content": "Email"},
                        {"name": "B", "content": "Phone"},
                        {"name": "C", "content": "Text"},
                        {"name": "D", "content": "Letter"},
                    ],
                    "answerLimitMap": {"min": "2", "max": "4"},
                    "jsonConfig": {},
                    "config": None,
                    "pageNum": 0,
                },
            ],
        }
        questions = parse_questions(payload)
        self.assertEqual(len(questions), 2)
        self.assertEqual(questions[0]["type"], "single")
        self.assertTrue(questions[0]["required"])
        self.assertEqual([o["id"] for o in questions[0]["options"]], ["A", "B"])
        self.assertEqual(questions[1]["type"], "multiple")
        self.assertEqual((questions[1]["minimum"], questions[1]["maximum"]), (2, 4))

    def test_parse_questions_options_only_filters_ismust_and_flags_unknown_keys(self):
        only_options = {
            "questioncount": 1,
            "questionlist": [
                {
                    "id": 9003,
                    "type": 0,
                    "content": "Pick one",
                    "ismust": 1,
                    "options": json.dumps([
                        {"name": "A", "content": "Yes"},
                        {"name": "B", "content": "No"},
                        {"ismust": "1"},
                    ]),
                    "jsonConfig": {},
                    "pageNum": 0,
                }
            ],
        }
        qs = parse_questions(only_options)
        self.assertEqual(qs[0]["type"], "single")
        self.assertEqual([o["id"] for o in qs[0]["options"]], ["A", "B"])

        # 未知扩展键即使 answer 中未出现，也应保持未适配（fail-closed）
        extra_key = {
            "questioncount": 1,
            "questionlist": [
                {
                    "id": 9004,
                    "type": 0,
                    "content": "Pick one with other input",
                    "ismust": 1,
                    "options": json.dumps([
                        {"name": "A", "content": "Yes"},
                        {"name": "B", "content": "Other", "requiresText": True},
                    ]),
                    "answer": [
                        {"name": "A", "content": "Yes"},
                        {"name": "B", "content": "Other"},
                    ],
                    "jsonConfig": {},
                    "pageNum": 0,
                }
            ],
        }
        qs2 = parse_questions(extra_key)
        self.assertEqual(qs2[0]["type"], "unsupported")

    def test_parse_questions_rejects_invalid_answer_limit_map(self):
        for bad_limit in (
            {"min": "0", "max": "0"},
            {"min": "3", "max": "2"},
            {"min": "1", "max": "5"},
            {"min": "-1", "max": "2"},
            {"min": "abc", "max": "2"},
            {"min": True, "max": 2},
        ):
            with self.subTest(limit=bad_limit):
                payload = {
                    "questioncount": 1,
                    "questionlist": [
                        {
                            "id": 9005,
                            "type": 1,
                            "content": "Choose",
                            "options": json.dumps([
                                {"name": "A", "content": "One"},
                                {"name": "B", "content": "Two"},
                            ]),
                            "answerLimitMap": bad_limit,
                            "jsonConfig": {},
                            "pageNum": 0,
                        }
                    ],
                }
                with self.assertRaises(PlatformResponseError):
                    parse_questions(payload)

    def test_activity_job_non_job_vs_required_vs_unlinked(self):
        # 已按 mid 关联服务端附件，既无 job 又无 jobid（仅有编辑器 _jobid） -> 非任务点
        non_job = _activity_job(
            {
                "type": "vote",
                "mid": "m-vote-1",
                "property": {"module": "insertvote", "mid": "m-vote-1", "id": "7001", "_jobid": "999"},
            },
            linked=True,
        )
        self.assertIs(non_job["required"], False)
        self.assertFalse(non_job["server_finished"])

        # 未关联服务端附件（如缺少 mArg） -> 资格未知
        unlinked = _activity_job(
            {"property": {"module": "insertvote", "mid": "m-vote-2", "id": "7002", "_jobid": "999"}},
            linked=False,
        )
        self.assertIsNone(unlinked["required"])

        # 带 jobid 且无 job -> 服务端已完成
        finished = _activity_job(
            {
                "type": "vote",
                "mid": "m-vote-3",
                "jobid": "j-3",
                "property": {"module": "insertvote", "mid": "m-vote-3", "id": "7003", "jobid": "j-3"},
            },
            linked=True,
        )
        self.assertIsNone(finished["required"])
        self.assertTrue(finished["server_finished"])

        # 通过 decode_course_card 端到端核验
        marg = {
            "defaults": {"knowledgeid": "100", "cardid": "c1", "cpi": "1", "ktoken": "k"},
            "attachments": [
                {
                    "type": "vote",
                    "mid": "m-vote-1",
                    "property": {"module": "insertvote", "mid": "m-vote-1", "id": "7001", "_jobid": "999"},
                }
            ],
        }
        iframe_data = json.dumps({"id": 3001, "title": "Survey", "_jobid": "999", "mid": "m-vote-1"})
        html = f"<script>mArg = {json.dumps(marg)};</script><iframe module='insertvote' data='{iframe_data}'></iframe>"
        jobs, _ = decode_course_card(html)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["type"], "activity")
        self.assertIs(jobs[0]["required"], False)

    def test_activity_generator_retries_omitted_questions_and_parses_numeric_ids(self):
        from api.activity import ActivityContext
        from chaoxing_desktop.activity import ActivityGenerator

        ai = Mock()
        ai.complete.side_effect = [
            '{"answers": []}',
            '```json\n{"thought": "ok", "answers": [{"question_id": 7000088094575, "option_ids": "B"}, {"question_id": "7000088094576", "option_ids": ["A", "C"]}]}\n```',
        ]
        router = _router(ai=ai)
        router.checked_ai = True
        ctx = ActivityContext(
            uid="u1", course_id="c1", clazz_id="cl1", namespace="mobilelearn:1", activity_id="a1",
            title="Are you addicted to smartphones?",
            questions=[
                {"id": "7000088094575", "type": "single", "title": "Hours?", "required": True,
                 "options": [{"id": "A", "text": "<1h"}, {"id": "B", "text": "1-3h"}], "minimum": 1, "maximum": 1},
                {"id": "7000088094576", "type": "multiple", "title": "Usage?", "required": True,
                 "options": [{"id": "A", "text": "Chat"}, {"id": "B", "text": "Games"}, {"id": "C", "text": "Video"}], "minimum": 1, "maximum": 3},
            ],
            kind="survey", can_submit=True, participation="absent",
        )
        answers = ActivityGenerator(router).generate(
            ctx, {"choice_strategy": "ai", "text_strategy": "ai", "reply_level": "concise"}
        )
        self.assertEqual(ai.complete.call_count, 2)
        self.assertTrue(all(a["valid"] for a in answers))
        self.assertEqual(answers[0]["option_ids"], ["B"])
        self.assertEqual(answers[1]["option_ids"], ["A", "C"])

    def test_activity_runner_regenerates_stale_failed_draft_and_preserves_reason(self):
        import tempfile
        from api.activity import ActivityContext
        from chaoxing_desktop.activity import ActivityRunner, structure_digest
        from chaoxing_desktop.activity_store import ActivityStore, activity_key

        ctx = ActivityContext(
            uid="u1", course_id="c1", clazz_id="cl1", namespace="mobilelearn:1", activity_id="a1",
            title="Are you addicted to smartphones?",
            questions=[
                {"id": "7000088094575", "type": "single", "title": "Hours?", "required": True,
                 "options": [{"id": "A", "text": "<1h"}, {"id": "B", "text": "1-3h"}], "minimum": 1, "maximum": 1},
            ],
            kind="survey", can_submit=True, participation="absent",
        )
        cfg = {
            "activity": {
                "enabled": "true",
                "auto_submit": "false",
                "choice_strategy": "ai",
                "text_strategy": "ai",
                "reply_level": "concise",
            }
        }
        strategy = json.dumps({"choice_strategy": "ai", "reply_level": "concise", "text_strategy": "ai"}, sort_keys=True)
        ai = Mock()
        ai.complete.return_value = '{"answers": [{"question_id": "7000088094575", "option_ids": ["B"]}]}'
        router = _router(ai=ai)
        router.checked_ai = True
        channel = Mock()
        adapter = Mock()
        adapter.resolve.return_value = ctx
        job = {"type": "activity", "required": True, "isPassed": False, "server_finished": False, "mid": "m1", "jobid": "j1"}

        with tempfile.TemporaryDirectory() as tmp:
            store = ActivityStore(Path(tmp))
            key = activity_key(*ctx.identity)
            # 预先写入一份此前失败留下的无效草稿，验证重新运行时会自动重新生成而非永久卡死
            store.save(
                key,
                state="draft",
                digest=structure_digest(ctx),
                strategy=strategy,
                answers=[{"question_id": "7000088094575", "option_ids": [], "source": "", "valid": False, "reason": "AI 未解决该题。"}],
            )
            runner = ActivityRunner(cfg, channel, router, adapter, Path(tmp))
            outcome = runner.process({"courseId": "c1", "clazzId": "cl1", "title": "专业英语"}, job, {"cardid": "card1"})
            self.assertEqual(outcome.stage, "draft")
            self.assertEqual(ai.complete.call_count, 1)
            saved = store.load(key)
            self.assertTrue(saved["answers"][0]["valid"])
            self.assertEqual(saved["answers"][0]["option_ids"], ["B"])


READING_HTML = """
<form id="form1">
  <h2 class="mark_title">Reading A - Task 1</h2>
  <input type="hidden" name="courseId" value="1" />
  <div class="singleQuesId" data="215896837">
    <div class="TiMu newTiMu" data="15">
      <div class="Zy_TItle"><div class="clearfix">【阅读理解】<p>Choose the best answer.</p></div></div>
      <div class="readComprehensionQues" data="215896837">
        <div class="readCompreHensionItem">
          <input type="hidden" name="readCompreHension-childType" value="0" />
          <input type="hidden" name="readCompreHension-childId" value="sub-1" />
          <div class="clear"><i class="index">(1) [单选题]</i><div class="clearfix"><p>Return to home screen?</p></div></div>
          <input type="hidden" id="answer215896837sub-1" name="answer215896837sub-1" value="" />
          <ul class="readingItem215896837" itemId="sub-1" data="215896837sub-1" qtype="0">
            <li><label><span data="A">A</span></label><a class="fl after"><p>Flick wrist</p></a></li>
            <li><label><span data="B">B</span></label><a class="fl after"><p>Swipe up from bottom</p></a></li>
          </ul>
        </div>
        <div class="readCompreHensionItem">
          <input type="hidden" name="readCompreHension-childType" value="3" />
          <input type="hidden" name="readCompreHension-childId" value="sub-2" />
          <div class="clear"><i class="index">(2) [判断题]</i><div class="clearfix"><p>Status icons show battery.</p></div></div>
          <input type="hidden" id="answer215896837sub-2" name="answer215896837sub-2" value="" />
          <ul class="readingItem215896837" itemId="sub-2" data="215896837sub-2" qtype="3"></ul>
        </div>
      </div>
      <input type="hidden" name="answer215896837" id="answer215896837" value="" />
      <input type="hidden" name="answertype215896837" id="answertype215896837" value="15" />
    </div>
  </div>
</form>
"""

LISTENING_HTML = """
<form id="form1">
  <h2 class="mark_title">Listening B - Task 1</h2>
  <div class="singleQuesId" data="215896836">
    <div class="TiMu newTiMu" data="19">
      <div class="Zy_TItle"><div class="clearfix">【听力题】<p>Fill in the blanks using the word bank: functions, keyboard.</p></div></div>
      <div class="readComprehensionQues" data="215896836">
        <div class="readCompreHensionItem">
          <input type="hidden" name="readCompreHension-childType" value="2" />
          <input type="hidden" name="readCompreHension-childId" value="sub-blank" />
          <div class="clear"><i class="index">(1) [填空题]</i><div class="clearfix"><p>My phone has (1)___ and a (2)___.</p></div></div>
          <input type="hidden" id="blankNum215896836sub-blank" value="2" />
          <ul class="readingItem215896836" itemId="sub-blank" data="215896836sub-blank" qtype="2">
            <textarea id="answerEditor215896836sub-blank1" name="answerEditorsub-blank1"></textarea>
            <textarea id="answerEditor215896836sub-blank2" name="answerEditorsub-blank2"></textarea>
          </ul>
        </div>
      </div>
      <input type="hidden" name="answer215896836" id="answer215896836" value="" />
      <input type="hidden" name="answertype215896836" id="answertype215896836" value="19" />
    </div>
  </div>
</form>
"""


class CompoundQuestionTest(unittest.TestCase):
    def test_decode_and_normalize_reading_compound_question(self):
        decoded = decode_questions_info(READING_HTML)
        self.assertEqual(len(decoded["questions"]), 1)
        q = decoded["questions"][0]
        self.assertEqual(q["type"], "reading")
        self.assertTrue(q["compound_layout"]["supported"])
        self.assertEqual(len(q["compound_layout"]["items"]), 2)

        router = _router()
        display = router.normalize(json.dumps({"1": "B", "2": "正确"}, ensure_ascii=False), q)
        self.assertEqual(display, "(1) B；(2) 正确")
        self.assertEqual(
            q["desktop_compound_answers"],
            {
                "sub-1": {"type": 0, "answer": "B"},
                "sub-2": {"type": 3, "answer": True},
            },
        )

        # 缺少子题或选项无效时拒绝
        self.assertIsNone(router.normalize(json.dumps({"1": "B"}), q))
        self.assertIsNone(router.normalize(json.dumps({"1": "Z", "2": "正确"}), q))

    def test_decode_and_normalize_listening_completion_compound_question(self):
        decoded = decode_questions_info(LISTENING_HTML)
        q = decoded["questions"][0]
        self.assertEqual(q["type"], "listening")
        self.assertTrue(q["compound_layout"]["supported"])
        self.assertEqual(q["compound_layout"]["items"][0]["blank_count"], 2)

        router = _router()
        display = router.normalize(json.dumps({"1": ["functions", "keyboard"]}), q)
        self.assertEqual(display, "(1) functions / keyboard")
        self.assertEqual(
            q["desktop_compound_answers"],
            {
                "sub-blank": {
                    "type": 2,
                    "answer": [
                        {"content": "functions", "name": "1"},
                        {"content": "keyboard", "name": "2"},
                    ],
                }
            },
        )
        # 空数不匹配时拒绝
        self.assertIsNone(router.normalize(json.dumps({"1": ["functions"]}), q))

    def test_compound_missing_hidden_answer_and_unknown_type_fail_closed(self):
        broken_html = READING_HTML.replace('name="answer215896837"', 'name="otherField"')
        decoded = decode_questions_info(broken_html)
        q = decoded["questions"][0]
        self.assertFalse(q["compound_layout"]["supported"])

        router = _router()
        self.assertIsNone(router.normalize(json.dumps({"1": "B", "2": "正确"}), q))

        # 未知题型不得被归一化为可提交答案
        unknown_q = {"id": "999", "type": "unknown", "title": "Unknown", "options": ""}
        self.assertIsNone(router.normalize("anything", unknown_q))

    def test_study_work_serializes_compound_json_and_blocks_unknown(self):
        ai = Mock(spec=AIClient)
        ai.config = {"vision": "false", "retries": "0", "check_connection": "false"}
        ai.last_metrics = {"requests": 1, "retries": 0, "elapsed_ms": 10}
        ai.image_encoder = None
        ai.query.side_effect = lambda q, **kw: (
            kw["normalize"](json.dumps({"1": "B", "2": "正确"}, ensure_ascii=False), q)
            if q["type"] == "reading"
            else kw["normalize"](json.dumps({"1": ["functions", "keyboard"]}), q)
        )
        router = _router(ai=ai)
        router.checked_ai = True

        cx = Chaoxing(tiku=router)
        cx._check_work_result = Mock(return_value={"score": 100.0, "all_correct": True, "unknown": 0})

        posted_forms = []

        def fake_post(session, form):
            posted_forms.append(dict(form))
            resp = Mock(status_code=200)
            resp.json.return_value = {"status": True, "msg": "ok"}
            return resp

        cx._post_work_once = fake_post

        fake_session = Mock()
        fake_session.get.return_value = Mock(status_code=200, text=READING_HTML)
        course = {"courseId": "267649750", "clazzId": "160547920", "title": "专业英语"}
        job = {"jobid": "work-1", "enc": "e"}
        info = {"knowledgeid": "k1", "ktoken": "t", "cpi": "c"}

        with patch.object(SessionManager, "get_session", return_value=fake_session):
            res = cx.study_work(course, job, info)
        self.assertEqual(res, StudyResult.SUCCESS)
        self.assertEqual(len(posted_forms), 1)
        self.assertEqual(posted_forms[0]["pyFlag"], "")
        self.assertEqual(posted_forms[0]["answertype215896837"], "15")
        self.assertEqual(
            json.loads(posted_forms[0]["answer215896837"]),
            [{"sub-1": {"type": 0, "answer": "B"}, "sub-2": {"type": 3, "answer": True}}],
        )

        # 未知题型即使被返回字符串也绝不能被提交（pyFlag 保持 "1" 仅暂存）
        unknown_html = """
        <form id="form1">
          <div class="singleQuesId" data="888">
            <div class="TiMu newTiMu" data="99">
              <div class="Zy_TItle"><p>未知题型</p></div>
              <input type="hidden" name="answer888" value="" />
              <input type="hidden" name="answertype888" value="99" />
            </div>
          </div>
        </form>
        """
        posted_forms.clear()
        fake_session.get.return_value = Mock(status_code=200, text=unknown_html)
        with patch.object(SessionManager, "get_session", return_value=fake_session):
            res2 = cx.study_work(course, job, info)
        self.assertEqual(res2, StudyResult.PENDING)
        self.assertEqual(posted_forms[0]["pyFlag"], "1")
        self.assertEqual(posted_forms[0]["answer888"], "")

    def test_literal_html_img_code_examples_preserved_without_image_missing(self):
        from chaoxing_desktop.text import plain_text, question_parts

        html = """
        <form id="form1">
          <div class="singleQuesId" data="405897739">
            <div class="TiMu newTiMu" data="0">
              <div class="Zy_TItle"><div class="clearfix"><p>标签&lt;img src=”pic1.gif” align=”center”&gt;和&lt;IMG&gt;的作用是（ ）</p></div></div>
              <ul>
                <li aria-label="A. 插入图片">&lt;img&gt; 插入图片</li>
                <li aria-label="B. 换行">&lt;br&gt; 换行</li>
              </ul>
              <input type="hidden" name="answer405897739" value="" />
              <input type="hidden" name="answertype405897739" value="0" />
            </div>
          </div>
        </form>
        """
        q = decode_questions_info(html)["questions"][0]
        self.assertFalse(q["unsupported_attachment"])
        parts = list(question_parts(q["title"] + "\n" + q["options"]))
        self.assertFalse(any(is_img for is_img, _ in parts))
        self.assertIn("<img src=”pic1.gif” align=”center”>", plain_text(q["title"]))
        self.assertIn("<IMG>", plain_text(q["title"]))
        # 真实远程图片仍然被识别为图片
        real_parts = list(question_parts('求 <img src="https://p.ananas.chaoxing.com/a.png"> 面积'))
        self.assertTrue(any(is_img and url == "https://p.ananas.chaoxing.com/a.png" for is_img, url in real_parts))

    def test_non_image_attachments_marked_pending_with_exact_reason_while_empty_attach_ignored(self):
        rar_html = """
        <form id="form1">
          <div class="singleQuesId" data="405896591">
            <div class="TiMu newTiMu" data="8">
              <div class="Zy_TItle"><div class="clearfix">
                <span class="newZy_TItle">【其它】</span>
                <p>请根据PPT要求制作页面，参考素材如下：</p>
                <p class="attach"><img src="/js/editor20150812/dialogs/attachment_new/fileTypeImages/icon_rar.gif"/><a href="/ueditorupload/read?objectId=abc123" type="rar">素材.rar</a></p>
              </div></div>
              <textarea id="answer405896591" name="answer405896591"></textarea>
              <input type="hidden" name="answertype405896591" value="8" />
            </div>
          </div>
          <div class="singleQuesId" data="406109052">
            <div class="TiMu newTiMu" data="0">
              <div class="Zy_TItle"><div class="clearfix"><p>普通单选题</p><p class="attach"></p></div></div>
              <ul><li aria-label="A. 正确选项">A. 正确选项</li><li aria-label="B. 错误选项">B. 错误选项</li></ul>
              <input type="hidden" name="answer406109052" value="" />
              <input type="hidden" name="answertype406109052" value="0" />
            </div>
          </div>
          <div class="singleQuesId" data="405898794">
            <div class="TiMu newTiMu" data="19">
              <div class="Zy_TItle"><div class="clearfix">
                <p>Listen to the audio</p>
                <iframe class="ans-insertaudio-module" module="_insertaudio" src="/ananas/common-modules/audioplay/audioplay.html?objectid=xyz">[音频]</iframe>
              </div></div>
              <input type="hidden" name="answer405898794" value="" />
              <input type="hidden" name="answertype405898794" value="19" />
            </div>
          </div>
        </form>
        """
        qs = decode_questions_info(rar_html)["questions"]
        self.assertTrue(qs[0]["unsupported_attachment"])
        self.assertNotIn("icon_rar.gif", qs[0]["title"])
        self.assertFalse(qs[1]["unsupported_attachment"])
        self.assertTrue(qs[2]["unsupported_attachment"])

        ai = Mock(spec=AIClient)
        ai.config = {"vision": "true", "retries": "0", "check_connection": "false"}
        ai.last_metrics = {"requests": 1, "retries": 0, "elapsed_ms": 5}
        ai.image_encoder = None
        ai.query.side_effect = lambda q, **kw: kw["normalize"]("A", q)

        buf = io.StringIO()
        cfg = to_payload(defaults())
        cfg["desktop"]["random_fallback"] = "true"
        router = AnswerRouter(cfg, Channel(buf, io.StringIO(), lambda s: s), ai=ai)
        router.checked_ai = True
        ans = router.query_all(qs)

        # 带 rar / 音频附件的题必须保持 None 且不触发 AI / 随机补全；空 p.attach 的普通单选正常作答
        self.assertIsNone(ans[0])
        self.assertIsNotNone(ans[1])
        self.assertIsNone(ans[2])
        self.assertEqual(ai.query.call_count, 1)

        events = [json.loads(line) for line in buf.getvalue().splitlines()]
        latest = {}
        for ev in events:
            if ev.get("type") == "question_result":
                latest[ev["record"]["question_id"]] = ev["record"]
        self.assertEqual(latest["405896591"]["stage"], "pending")
        self.assertEqual(latest["405896591"]["reason"], "有不支持的附件")
        self.assertEqual(latest["405898794"]["stage"], "pending")
        self.assertEqual(latest["405898794"]["reason"], "有不支持的附件")


if __name__ == "__main__":
    unittest.main()
