"""章节测验填空题（含官方 UEditor answerEditor 表单）解析、AI 补全与提交序列化离线测试。"""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "chaoxing"))

from api.base import Chaoxing, SessionManager, StudyResult
from api.decode import _process_question, decode_questions_info
from chaoxing_desktop.answers import AIClient, AnswerRouter
from chaoxing_desktop.config import defaults, to_payload
from chaoxing_desktop.worker import Channel
import requests


def _make_channel():
    return Channel(io.StringIO(), io.StringIO(), lambda s: s)


def _question(fields_html: str, qid: str = "405991164") -> dict:
    html = (
        f'<div class="singleQuesId" data="{qid}">'
        f'<div class="TiMu newTiMu" data="2">'
        f'<div class="Zy_TItle"><span class="newZy_TItle">【填空题】</span>'
        f'<p>示例填空题（    ）。</p></div>'
        f'{fields_html}'
        f'<input id="answertype{qid}" name="answertype{qid}" type="hidden" value="2"/>'
        f'</div></div>'
    )
    return _process_question(BeautifulSoup(html, "lxml").div)


class CompletionDecodeTest(unittest.TestCase):
    def test_official_ueditor_single_blank_end_to_end(self):
        html = """
        <form id="form1" method="post">
          <input type="hidden" name="pyFlag" value=""/>
          <input type="hidden" name="workRelationId" value="58788795"/>
          <div class="singleQuesId" data="405991164" id="question405991164">
            <div class="TiMu newTiMu" data="2">
              <div class="Zy_TItle clearfix">
                <i>1</i>
                <div class="clearfix"><span class="newZy_TItle">【填空题】</span>
                  <p>设计要求隔墙有地枕带时，应待地枕带（    ），并达到设计强度后，方可进行骨架安装。</p>
                </div>
              </div>
              <div class="clearfix">
                <ul class="Zy_ulTk">
                  <div class="blankItemDiv">
                    <span class="tiankong">第1空：</span>
                    <div class="blankItemInp">
                      <div class="InpDIV" id="inpDiv4059911641" style="display: none;"></div>
                      <div class="textDIV">
                        <textarea id="answerEditor4059911641" name="answerEditor4059911641"></textarea>
                        <script>var e = UE.getEditor("answerEditor4059911641", {'toolbars': []});</script>
                      </div>
                    </div>
                  </div>
                  <input name="tiankongsize405991164" type="hidden" value="1"/>
                </ul>
                <input id="answertype405991164" name="answertype405991164" type="hidden" value="2"/>
              </div>
            </div>
          </div>
        </form>
        """
        form_data = decode_questions_info(html)
        self.assertEqual(form_data["tiankongsize405991164"], "1")
        q = form_data["questions"][0]
        self.assertEqual(q["type"], "completion")
        self.assertTrue(q["completion_layout"]["supported"])
        self.assertEqual(q["completion_layout"]["protocol"], "answer_editor")
        self.assertEqual(q["blank_count"], 1)
        self.assertEqual(q["completion_fields"], ["answerEditor4059911641"])

        cfg = to_payload(defaults())
        cfg["tiku"]["submit"] = "true"
        cfg["ai"]["enabled"] = "true"
        cfg["ai"]["check_connection"] = "false"
        fake_ai = Mock(last_metrics=dict(requests=1, retries=0, elapsed_ms=12))
        fake_ai.query.return_value = json.dumps(["浇筑完成"], ensure_ascii=False)
        router = AnswerRouter(cfg, _make_channel(), ai=fake_ai)

        client = Chaoxing(tiku=router)
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, text=html)
        session.post.return_value = Mock(status_code=200, json=Mock(return_value={"status": True, "msg": "ok"}))
        with patch.object(SessionManager, "get_session", return_value=session), patch.object(
            client, "_check_work_result", return_value=None
        ):
            result = client.study_work(
                {"courseId": "266075572", "clazzId": "155658566", "cpi": "1"},
                {"jobid": "work-1", "enc": "enc"},
                {"knowledgeid": "1219925924", "ktoken": "k", "cpi": "1"},
            )

        self.assertIs(result, StudyResult.SUCCESS)
        fake_ai.query.assert_called_once()
        submitted = session.post.call_args.kwargs["data"]
        self.assertEqual(submitted["pyFlag"], "")
        self.assertEqual(submitted["answertype405991164"], "2")
        self.assertEqual(submitted["tiankongsize405991164"], "1")
        self.assertEqual(submitted["answerEditor4059911641"], "浇筑完成")
        self.assertNotIn("answer405991164", submitted)

    def test_official_ueditor_multi_blank_order_and_serialization(self):
        q = _question(
            '<textarea id="answerEditor91" name="answerEditor91"></textarea>'
            '<textarea id="answerEditor92" name="answerEditor92"></textarea>'
            '<input type="hidden" name="tiankongsize9" value="2"/>',
            qid="9",
        )
        self.assertTrue(q["completion_layout"]["supported"])
        self.assertEqual(q["completion_layout"]["protocol"], "answer_editor")
        self.assertEqual(q["blank_count"], 2)
        self.assertEqual(q["completion_fields"], ["answerEditor91", "answerEditor92"])

        cfg = to_payload(defaults())
        cfg["tiku"]["submit"] = "true"
        router = AnswerRouter(cfg, _make_channel())
        router.DISABLE = False
        router.query_all = Mock(return_value=[json.dumps(["80", "443"])])
        client = Chaoxing(tiku=router)
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, text="fixture")
        session.post.return_value = Mock(status_code=200, json=Mock(return_value={"status": True, "msg": "ok"}))
        with patch.object(SessionManager, "get_session", return_value=session), patch(
            "api.base.decode_questions_info", return_value={"questions": [q]}
        ), patch.object(client, "_check_work_result", return_value=None):
            result = client.study_work(
                {"courseId": "c", "clazzId": "l", "cpi": "1"},
                {"jobid": "w", "enc": "e"},
                {"knowledgeid": "p", "ktoken": "k", "cpi": "1"},
            )
        self.assertIs(result, StudyResult.SUCCESS)
        submitted = session.post.call_args.kwargs["data"]
        self.assertEqual(submitted["answerEditor91"], "80")
        self.assertEqual(submitted["answerEditor92"], "443")
        self.assertEqual(submitted["tiankongsize9"], "2")
        self.assertNotIn("answer9", submitted)

    def test_named_inputs_protocol_preserved(self):
        q = _question(
            '<textarea id="e1" name="answer9_1">old</textarea>'
            '<input type="text" name="answer9_2" value="prev"/>',
            qid="9",
        )
        self.assertTrue(q["completion_layout"]["supported"])
        self.assertEqual(q["completion_layout"]["protocol"], "named_inputs")
        self.assertEqual(q["blank_count"], 2)
        self.assertEqual(q["completion_fields"], ["answer9_1", "answer9_2"])

    def test_unsafe_or_mismatched_completion_layouts_still_rejected(self):
        cases = [
            # tiankongsize 与 textarea 数量不一致
            '<textarea name="answerEditor91"></textarea><input type="hidden" name="tiankongsize9" value="2"/>',
            # 编号不连续
            '<textarea name="answerEditor92"></textarea><input type="hidden" name="tiankongsize9" value="1"/>',
            # 顺序颠倒
            '<textarea name="answerEditor92"></textarea><textarea name="answerEditor91"></textarea>',
            # 混用 answer 与 answerEditor
            '<textarea name="answer9_1"></textarea><textarea name="answerEditor92"></textarea>',
            # 缺少 name
            '<textarea id="answerEditor91"></textarea>',
            # 隐藏答案域
            '<textarea name="answerEditor91"></textarea><input type="hidden" name="answer9" value=""/>',
            '<input type="hidden" name="answerEditor91" value=""/>',
            # 富文本占位容器
            '<script type="text/plain" id="answerEditor91"></script>',
            '<textarea name="answerEditor91"></textarea><div contenteditable="true"></div>',
            # 重复字段名
            '<textarea name="answerEditor91"></textarea><textarea name="answerEditor91"></textarea>',
            # 额外未映射文本输入框
            '<textarea name="answerEditor91"></textarea><input type="text" name="extra"/>',
        ]
        for fields_html in cases:
            with self.subTest(fields_html=fields_html):
                q = _question(fields_html, qid="9")
                self.assertFalse(q["completion_layout"]["supported"])
                self.assertTrue(q["completion_layout"]["reason"])
                self.assertIsNone(q["blank_count"])
                self.assertEqual(q["completion_fields"], [])

    def test_quiz_context_paragraph_spacing_and_short_term_completion(self):
        html = """
        <h3>China's Story - Notes</h3>
        <form id="form1" method="post">
          <h3 class="newTestType">一. 填空题（共2题）</h3>
          <div class="singleQuesId" data="216054173">
            <div class="TiMu newTiMu" data="2">
              <div class="Zy_TItle">
                <span class="newZy_TItle">【填空题】</span>
                <p>Mobile Devices - Translating A - Task 1</p>
                <p>Complete the parameters in English.</p>
              </div>
              <ul class="Zy_ulTk">
                <textarea id="answerEditor2160541731" name="answerEditor2160541731"></textarea>
                <input name="tiankongsize216054173" type="hidden" value="1"/>
              </ul>
              <input name="answertype216054173" type="hidden" value="2"/>
            </div>
          </div>
          <div class="singleQuesId" data="216054174">
            <div class="TiMu newTiMu" data="2">
              <div class="Zy_TItle"><span class="newZy_TItle">【填空题】</span><p>技术创新</p></div>
              <ul class="Zy_ulTk">
                <textarea id="answerEditor2160541741" name="answerEditor2160541741"></textarea>
                <input name="tiankongsize216054174" type="hidden" value="1"/>
              </ul>
              <input name="answertype216054174" type="hidden" value="2"/>
            </div>
          </div>
        </form>
        """
        parsed = decode_questions_info(html)
        self.assertEqual(parsed["work_title"], "China's Story - Notes")
        q0, q1 = parsed["questions"]
        self.assertIn("Task 1 Complete", q0["title"])
        self.assertEqual(q1["quiz_title"], "China's Story - Notes")

        cfg = to_payload(defaults())
        cfg["tiku"]["submit"] = "true"
        cfg["ai"].update(
            enabled="true",
            check_connection="false",
            retries="1",
            endpoint="https://model.invalid:8443/v1",
            key="k",
            model="m",
            min_interval_seconds="0",
        )
        ai = AIClient(cfg["ai"])
        seen_payloads = []

        def fake_post(_owner, _method, _url, **kwargs):
            seen_payloads.append(kwargs["json"]["messages"])
            user_text = kwargs["json"]["messages"][-1]["content"][0]["text"]
            resp = requests.Response()
            resp.status_code = 200
            resp.headers["Content-Type"] = "application/json"
            if "技术创新" in user_text:
                # 模拟首轮返回空数组后触发自纠错重试并成功给出英文翻译。
                tech_calls = sum(1 for m in seen_payloads if "技术创新" in m[-1]["content"][0]["text"])
                body = {"choices": [{"message": {"content": '{"Answer":[]}' if tech_calls == 1 else '{"Answer":["technological innovation"]}'}}]}
            else:
                body = {"choices": [{"message": {"content": '{"Answer":["screen size"]}'}}]}
            resp._content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            resp._content_consumed = True
            return resp

        router = AnswerRouter(cfg, _make_channel(), ai=ai)
        client = Chaoxing(tiku=router)
        client.desktop_media_context = SimpleNamespace(chapter="1.5.2 China's Story")
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, text=html)
        session.post.return_value = Mock(status_code=200, json=Mock(return_value={"status": True, "msg": "ok"}))
        with patch.object(SessionManager, "get_session", return_value=session), patch(
            "chaoxing_desktop.answers.service_request", side_effect=fake_post
        ), patch.object(client, "_check_work_result", return_value=None):
            result = client.study_work(
                {"courseId": "267649750", "clazzId": "1", "cpi": "1", "title": "《专业英语》2026秋-2027春"},
                {"jobid": "work-1", "enc": "e"},
                {"knowledgeid": "1256840195", "ktoken": "k", "cpi": "1"},
            )
        self.assertIs(result, StudyResult.SUCCESS)
        # AI 请求携带课程、章节与测验背景，且重试反馈明确要求非空数组。
        tech_msgs = [m for m in seen_payloads if "技术创新" in m[-1]["content"][0]["text"]]
        self.assertEqual(len(tech_msgs), 2)
        self.assertIn("课程：《专业英语》2026秋-2027春", tech_msgs[0][-1]["content"][0]["text"])
        self.assertIn("测验：China's Story - Notes", tech_msgs[0][-1]["content"][0]["text"])
        self.assertTrue(any("不要返回空数组" in m["content"] for m in tech_msgs[1] if m["role"] == "system"))
        submitted = session.post.call_args.kwargs["data"]
        self.assertEqual(submitted["answerEditor2160541741"], "technological innovation")
        self.assertNotIn("work_title", submitted)

    def test_matching_question_type_11_end_to_end_and_rejection(self):
        html = """
        <h3>China's Story - Notes</h3>
        <form id="form1" method="post">
          <div class="singleQuesId" data="216054175" id="question216054175">
            <div class="TiMu newTiMu" data="11">
              <div class="Zy_TItle"><i>4</i><div><span class="newZy_TItle">【连线题】</span><p>Match the Chinese and English</p></div></div>
              <div class="matching" id="connLine_216054175">
                <ul class="ulTop firstUlList">
                  <li class="groupTitile">第一组数据</li>
                  <li><i>1、</i><div><a><p>碳中和</p></a></div></li>
                  <li><i>2、</i><div><a><p>低碳社会</p></a></div></li>
                  <li><i>3、</i><div><a><p>可持续发展</p></a></div></li>
                  <li><i>4、</i><div><a><p>探索未来</p></a></div></li>
                </ul>
                <ul class="ulTop secondUlList">
                  <li class="groupTitile">第二组数据</li>
                  <li><i>A、</i><div><a><p>sustainable development</p></a></div></li>
                  <li><i>B、</i><div><a><p>explore the future</p></a></div></li>
                  <li><i>C、</i><div><a><p>carbon neutrality</p></a></div></li>
                  <li><i>D、</i><div><a><p>low-carbon society</p></a></div></li>
                </ul>
                <ul class="ulTop thirdUlList">
                  <li class="lineOption" index="1"><select><option value=""></option><option value="A">A</option><option value="B">B</option><option value="C">C</option><option value="D">D</option></select></li>
                  <li class="lineOption" index="2"><select><option value=""></option><option value="A">A</option><option value="B">B</option><option value="C">C</option><option value="D">D</option></select></li>
                  <li class="lineOption" index="3"><select><option value=""></option><option value="A">A</option><option value="B">B</option><option value="C">C</option><option value="D">D</option></select></li>
                  <li class="lineOption" index="4"><select><option value=""></option><option value="A">A</option><option value="B">B</option><option value="C">C</option><option value="D">D</option></select></li>
                </ul>
              </div>
              <input type="hidden" name="answer216054175" value=""/>
              <input type="hidden" name="answertype216054175" value="11"/>
            </div>
          </div>
        </form>
        """
        parsed = decode_questions_info(html)
        q = parsed["questions"][0]
        self.assertEqual(q["type"], "matching")
        self.assertEqual(q["title"], "Match the Chinese and English")
        self.assertTrue(q["matching_layout"]["supported"])
        self.assertIn("第一组：", q["options"])
        self.assertIn("C. carbon neutrality", q["options"])

        cfg = to_payload(defaults())
        cfg["tiku"]["submit"] = "true"
        router = AnswerRouter(cfg, _make_channel())
        # 支持位置数组、显式序号配对与右侧文本，拒绝非法编号。
        self.assertEqual(router.normalize(["C", "D", "A", "B"], q), "1→C，2→D，3→A，4→B")
        self.assertEqual(router.normalize(["4-B", "1-C", "3-A", "2-D"], q), "1→C，2→D，3→A，4→B")
        self.assertEqual(
            router.normalize(["1-carbon neutrality", "2-low-carbon society", "3-sustainable development", "4-explore the future"], q),
            "1→C，2→D，3→A，4→B",
        )
        self.assertIsNone(router.normalize(["C", "D", "Z", "B"], q))

        # 端到端通过 AI 提交官方 getOneConnLineAnswer JSON 数组格式。
        fake_ai = Mock(last_metrics=dict(requests=1, retries=0, elapsed_ms=15))
        fake_ai.query.return_value = json.dumps(["C", "D", "A", "B"])
        cfg["ai"]["enabled"] = "true"
        cfg["ai"]["check_connection"] = "false"
        router_ai = AnswerRouter(cfg, _make_channel(), ai=fake_ai)
        client = Chaoxing(tiku=router_ai)
        session = Mock()
        session.get.return_value = SimpleNamespace(status_code=200, text=html)
        session.post.return_value = Mock(status_code=200, json=Mock(return_value={"status": True, "msg": "ok"}))
        with patch.object(SessionManager, "get_session", return_value=session), patch.object(
            client, "_check_work_result", return_value=None
        ):
            result = client.study_work(
                {"courseId": "267649750", "clazzId": "1", "cpi": "1", "title": "《专业英语》"},
                {"jobid": "work-1", "enc": "e"},
                {"knowledgeid": "1256840195", "ktoken": "k", "cpi": "1"},
            )
        self.assertIs(result, StudyResult.SUCCESS)
        submitted = session.post.call_args.kwargs["data"]
        self.assertEqual(submitted["answertype216054175"], "11")
        self.assertEqual(
            json.loads(submitted["answer216054175"]),
            [
                {"name": "1", "content": "C"},
                {"name": "2", "content": "D"},
                {"name": "3", "content": "A"},
                {"name": "4", "content": "B"},
            ],
        )

        # 缺少隐藏 answer 域的异常连线题必须拒绝且不调用 AI。
        broken = decode_questions_info(html.replace('name="answer216054175"', 'name="other"'))["questions"][0]
        self.assertFalse(broken["matching_layout"]["supported"])
        fake_ai.reset_mock()
        self.assertIsNone(router_ai.query(broken))
        fake_ai.query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
