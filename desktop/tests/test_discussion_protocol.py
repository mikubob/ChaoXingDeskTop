"""章节讨论 allowViewReply=0 / getTopic 本人回复核验与非任务点识别离线测试。"""
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "vendor" / "chaoxing") not in sys.path:
    sys.path.insert(0, str(ROOT / "vendor" / "chaoxing"))

from api.decode import _discussion_job, decode_course_card
from api.discussion import DiscussionAdapter, ReplyLookup, Topic


def _topic() -> Topic:
    return Topic(
        uid="335096565",
        course_id="267649750",
        clazz_id="160547920",
        space_id="space-1",
        topic_id="topic-uuid-1",
        numeric_id="729604369",
        title="Which mobile device do you like best? Why?",
        body="",
        detail_url="https://groupweb.chaoxing.com/course/topic/v3/bbs/space-1/topic-uuid-1/replysList",
        entry_url="https://mooc1.chaoxing.com/mooc-ans/bbscircle/chapter",
        token="tok",
        job_id="job-1",
        minimum=20,
        can_publish=True,
    )


def _adapter_with_data(handler) -> DiscussionAdapter:
    adapter = DiscussionAdapter.__new__(DiscussionAdapter)
    adapter.control = None
    adapter.data = Mock(side_effect=handler)
    return adapter


class DiscussionProtocolTest(unittest.TestCase):
    def test_own_reply_confirms_zero_via_get_topic_when_allow_view_reply_hides_list(self):
        topic = _topic()
        empty_poff = {"lastPage": 0, "maxPageSize": 1000, "needCount": False, "offsetField": "id", "pageSize": 20, "sortType": 2}

        def handler(path, params):
            if path in ("/pc/invitation/getTopReplyList", "/pc/invitation/getReplyList"):
                return {"status": True, "datas": [], "poff": empty_poff}
            if path == f"/course/topic/{topic.topic_id}/getTopic":
                return {
                    "status": True,
                    "datas": {
                        "uuid": topic.topic_id,
                        "bbsid": topic.space_id,
                        "id": int(topic.numeric_id),
                        "myReplysCount": 0,
                        "reply_count": 406,
                    },
                }
            raise AssertionError(f"Unexpected path: {path}")

        adapter = _adapter_with_data(handler)
        self.assertEqual(adapter.own_reply(topic), ReplyLookup(True))
        self.assertEqual(
            [c.args[0] for c in adapter.data.call_args_list],
            ["/pc/invitation/getTopReplyList", "/pc/invitation/getReplyList", f"/course/topic/{topic.topic_id}/getTopic"],
        )

    def test_own_reply_fails_closed_on_nonzero_count_or_mismatched_identity(self):
        topic = _topic()
        empty_poff = {"lastPage": 0, "pageSize": 20}
        for payload in (
            {"uuid": topic.topic_id, "bbsid": topic.space_id, "id": topic.numeric_id, "myReplysCount": 1},
            {"uuid": "other-uuid", "bbsid": topic.space_id, "id": topic.numeric_id, "myReplysCount": 0},
            {"uuid": topic.topic_id, "bbsid": "other-space", "id": topic.numeric_id, "myReplysCount": 0},
            {"uuid": topic.topic_id, "bbsid": topic.space_id, "id": "999", "myReplysCount": 0},
            {"uuid": topic.topic_id, "bbsid": topic.space_id, "id": topic.numeric_id, "myReplysCount": False},
            {"uuid": topic.topic_id, "bbsid": topic.space_id, "id": topic.numeric_id, "myReplysCount": "0"},
            {"uuid": topic.topic_id, "bbsid": topic.space_id, "id": topic.numeric_id},
        ):
            with self.subTest(payload=payload):
                def handler(path, params, body=payload):
                    if path == f"/course/topic/{topic.topic_id}/getTopic":
                        return {"status": True, "datas": body}
                    return {"status": True, "datas": [], "poff": empty_poff}

                adapter = _adapter_with_data(handler)
                self.assertEqual(adapter.own_reply(topic), ReplyLookup(False))

    def test_own_reply_skips_get_topic_when_last_page_is_confirmed(self):
        topic = _topic()

        def handler(path, params):
            if path == "/pc/invitation/getTopReplyList":
                return {"status": True, "datas": [], "poff": {"lastPage": 1}}
            if path == "/pc/invitation/getReplyList":
                return {"status": True, "datas": [], "poff": {"lastPage": 1}}
            raise AssertionError("Should not call getTopic when lastPage==1 already proves zero replies")

        adapter = _adapter_with_data(handler)
        self.assertEqual(adapter.own_reply(topic), ReplyLookup(True))

    def test_discussion_job_non_job_is_skipped_while_unverified_true_stays_unknown(self):
        # 平台显式标记 property.isJob=false 且无 jobid -> 明确非任务点 (required=False)
        non_job = _discussion_job({
            "mid": "m1",
            "property": {"module": "insertbbs", "mid": "m1", "title": "Expressing your own opinion", "isJob": False},
        })
        self.assertIs(non_job["required"], False)

        # 缺少顶层 job=true 时，绝不能仅凭 property.isJob=true 升级为必做
        unverified = _discussion_job({
            "mid": "m2",
            "property": {"module": "insertbbs", "mid": "m2", "title": "Unverified", "isJob": True},
        })
        self.assertIsNone(unverified["required"])

        # 顶层 job=true 正常识别为必做
        required = _discussion_job({
            "job": True,
            "jobid": "j1",
            "mid": "m3",
            "property": {"module": "insertbbs", "mid": "m3", "title": "Required", "isJob": True},
        })
        self.assertIs(required["required"], True)

        # 通过 decode_course_card 端到端验证 mArg 非任务点讨论卡
        marg = {
            "defaults": {"knowledgeid": "1256840139", "cardid": "c1", "cpi": "1", "ktoken": "k"},
            "attachments": [
                {
                    "mid": "m1",
                    "property": {"module": "insertbbs", "mid": "m1", "title": "Expressing your own opinion", "isJob": False},
                }
            ],
        }
        html = f"<script>mArg = {json.dumps(marg)};</script>"
        jobs, _ = decode_course_card(html)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["type"], "discussion")
        self.assertIs(jobs[0]["required"], False)
        self.assertFalse(jobs[0]["server_finished"])

    def test_completed_discussion_sets_server_finished_and_runner_skips_confirmed(self):
        from chaoxing_desktop.discussion import DiscussionRunner
        import tempfile

        # 超星在必做讨论通过后会移除顶层 job=true，但保留顶层 jobid
        completed_marg = {
            "defaults": {"knowledgeid": "1256840221", "cardid": "c1", "cpi": "1", "ktoken": "k"},
            "attachments": [
                {
                    "jobid": "1725173682480273",
                    "mid": "m-done",
                    "property": {
                        "module": "insertbbs",
                        "mid": "m-done",
                        "jobid": "1725173682480273",
                        "title": "What do you do with your mobile phones?",
                        "isJob": True,
                    },
                }
            ],
        }
        iframe_data = json.dumps({"mid": "m-done", "title": "What do you do with your mobile phones?"})
        html = (
            f"<script>mArg = {json.dumps(completed_marg)};</script>"
            f"<iframe src='/ananas/modules/insertbbs/index.html' data='{iframe_data}'></iframe>"
        )
        jobs, info = decode_course_card(html)
        self.assertEqual(len(jobs), 1)
        self.assertIsNone(jobs[0]["required"])
        self.assertTrue(jobs[0]["server_finished"])

        # 未关联到 mArg 的孤立 iframe 不可误判为已完成
        orphan_html = f"<iframe src='/ananas/modules/insertbbs/index.html' data='{json.dumps({'mid': 'm-orphan', 'jobid': 'j-1'})}'></iframe>"
        orphan_jobs, _ = decode_course_card(orphan_html)
        self.assertEqual(len(orphan_jobs), 1)
        self.assertFalse(orphan_jobs[0]["server_finished"])

        channel = Mock()
        adapter = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            runner = DiscussionRunner({"discussion": {"enabled": "true"}}, channel, Mock(), adapter, Path(tmp))
            outcome = runner.process({"courseId": "1", "clazzId": "2", "title": "专业英语"}, jobs[0], info)
            self.assertEqual(outcome.stage, "skipped")
            self.assertEqual(outcome.task_status, "confirmed")
            adapter.resolve.assert_not_called()

            orphan_outcome = runner.process({"courseId": "1", "clazzId": "2", "title": "专业英语"}, orphan_jobs[0], info)
            self.assertEqual(orphan_outcome.stage, "pending")
            self.assertEqual(orphan_outcome.task_status, "pending")


if __name__ == "__main__":
    unittest.main()
