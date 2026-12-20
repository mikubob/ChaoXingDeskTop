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
from chaoxing_desktop.answers import AnswerRouter
from chaoxing_desktop.config import defaults, to_payload
from chaoxing_desktop.worker import Channel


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


if __name__ == "__main__":
    unittest.main()
