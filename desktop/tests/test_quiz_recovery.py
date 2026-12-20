import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from chaoxing_desktop.quiz_attempts import QuizAttemptStore, QuizGuard

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'vendor' / 'chaoxing'))
from api.base import Chaoxing, StudyResult
from chaoxing_desktop.runtime import ChapterResult, process_chapter


class QuizRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.store = QuizAttemptStore(root, 'account', 'uid')
        self.course = dict(title='演示课程', courseId='1', clazzId='2')
        self.channel = Mock()
        self.router = Mock(DISABLE=False, COVER_RATE=1, RANDOM_FALLBACK=False)
        self.router.get_submit_params.return_value = ''
        self.router.query_all.return_value = ['A', 'B', '对', '错']
        self.router.choice_letters.side_effect = lambda answer, _: answer
        self.router.judgement_select.side_effect = lambda answer: answer == '对'
        self.post = Mock()
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = dict(status=True)
        self.context = SimpleNamespace(chapter='1.24 演示测验')
        self.client = SimpleNamespace(
            tiku=self.router, desktop_media_context=self.context,
            kwargs=dict(work_redo_enabled=True, work_max_retries=3),
            _post_work_once=self.post, _check_work_result=Mock(return_value={'score': 60}))
        self.enterContext(patch('api.base.SessionManager.get_session')).return_value.get.return_value.status_code = 200
        self.enterContext(patch('api.base.decode_questions_info', side_effect=self.form))

    @staticmethod
    def form(_):
        questions = [dict(id=str(i), type='single' if i < 2 else 'judgement', title='离线题',
                          answerField={f'answertype{i}': '0' if i < 2 else '3'}) for i in range(4)]
        return dict(workId='work-id', questions=questions)

    def run_work(self, lineage, reply='skip', *, resume=False):
        self.context.quiz_issue = None
        self.channel.ask.return_value = reply
        self.client.desktop_quiz_guard = QuizGuard(self.store, lineage, self.channel,
                                                   allow_recovery=not resume, account_label='演示账号')
        return Chaoxing.study_work(self.client, self.course, dict(jobid='work-id', enc=''),
                                    dict(knowledgeid='3', ktoken='', cpi=''))

    def test_lost_response_then_resume_skip_and_explicit_submit_once(self):
        self.post.side_effect = requests.ReadTimeout('sensitive')
        self.assertIs(self.run_work('first'), StudyResult.PENDING)
        self.assertIn('ReadTimeout', self.context.quiz_issue['reason'])
        self.assertNotIn('sensitive', self.context.quiz_issue['reason'])
        self.assertTrue(self.context.quiz_issue['unknown'])
        self.post.side_effect = None
        self.assertIs(self.run_work('first', 'submit'), StudyResult.PENDING)
        self.assertIs(self.run_work('other', 'submit', resume=True), StudyResult.PENDING)
        self.channel.ask.assert_not_called()
        self.assertIs(self.run_work('second'), StudyResult.PENDING)
        self.router.query_all.assert_called_once()
        self.post.assert_called_once()
        self.assertIn('1.24 演示测验', self.channel.ask.call_args.args[0])
        self.assertIs(self.run_work('third', 'submit'), StudyResult.SUCCESS)
        self.assertEqual(self.post.call_count, 2)
        form = self.post.call_args.args[1]
        self.assertEqual(form['pyFlag'], '')
        self.assertEqual([form[f'answer{i}'] for i in range(4)], ['A', 'B', 'true', 'false'])
        self.assertEqual(self.store.read(self.course)['id']['state'], 'accepted')
        self.assertIs(self.run_work('third', 'submit'), StudyResult.PENDING)
        self.assertEqual(self.post.call_count, 2)

    def test_draft_keeps_guard_and_respects_disabled_submit(self):
        self.store.begin(self.course, 'id', 'first')
        self.router.get_submit_params.return_value = '1'
        self.assertIs(self.run_work('second', 'submit'), StudyResult.PENDING)
        self.post.assert_not_called()
        self.assertNotIn('submit', [v['value'] for v in self.channel.ask.call_args.kwargs['choices']])
        self.router.get_submit_params.return_value = ''
        self.assertIs(self.run_work('third', 'draft'), StudyResult.PENDING)
        self.assertIn('已暂存', self.context.quiz_issue['reason'])
        self.assertFalse(self.context.quiz_issue['unknown'])
        self.assertEqual(self.post.call_args.args[1]['pyFlag'], '1')
        self.client._check_work_result.assert_not_called()
        self.assertEqual(self.store.read(self.course)['id']['state'], 'intent')

    def test_changed_record_or_missing_answer_prevents_write(self):
        self.store.begin(self.course, 'id', 'first')
        self.router.query_all.return_value = ['A', 'B', '对', None]
        self.assertIs(self.run_work('second', 'draft'), StudyResult.PENDING)
        self.assertIn('3/4', self.context.quiz_issue['reason'])

        def accept_during_lookup(questions, query_delay):
            self.store.accept(self.course, 'id', 'first')
            return ['A', 'B', '对', '错']

        self.router.query_all.side_effect = accept_during_lookup
        self.assertIs(self.run_work('third', 'submit'), StudyResult.PENDING)
        self.post.assert_not_called()

    def test_disk_error_blocks_write_without_leaking_path(self):
        with patch.object(self.store, 'begin', side_effect=OSError('private' * 100)):
            self.assertIs(self.run_work('first'), StudyResult.PENDING)
        self.assertNotIn('private', self.context.quiz_issue['reason'])
        self.post.assert_not_called()

    def test_unknown_takes_priority_over_earlier_draft_in_same_chapter(self):
        self.client.desktop_work_lock = threading.Lock()
        self.client.desktop_quiz_guard = QuizGuard(self.store, 'first', self.channel)
        self.client.study_work = Chaoxing.study_work.__get__(self.client)
        jobs = [dict(type='workid', jobid=f'work-{i}', enc='') for i in (1, 2)]
        self.client.get_job_list = Mock(return_value=(jobs, dict(knowledgeid='3', ktoken='', cpi='')))
        self.router.get_submit_params.side_effect = ['1', '']
        self.post.side_effect = [self.post.return_value, requests.ReadTimeout()]
        point = dict(title='演示章节')
        result = process_chapter(self.client, self.course, point, 1, 'task')
        self.assertIs(result, ChapterResult.PENDING)
        self.assertTrue(self.context.quiz_issue['unknown'])
        self.assertIn('任务点 2', self.context.quiz_issue['reason'])
        self.assertIn('ReadTimeout', self.context.quiz_issue['reason'])

    def test_recovery_http_error_or_invalid_receipt_never_releases_guard(self):
        self.store.begin(self.course, 'id', 'first')
        self.post.return_value.status_code = 502
        self.assertIs(self.run_work('second', 'submit'), StudyResult.PENDING)
        self.assertIn('HTTP 502', self.context.quiz_issue['reason'])
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = dict(status='true')
        self.assertIs(self.run_work('third', 'submit'), StudyResult.PENDING)
        self.assertIn('响应不可读', self.context.quiz_issue['reason'])
        self.assertEqual(self.store.read(self.course)['id']['state'], 'intent')

    def test_rejection_and_second_timeout_keep_original_protection(self):
        self.store.begin(self.course, 'id', 'first')
        self.post.return_value.json.return_value = dict(status=False)
        self.assertIs(self.run_work('second', 'submit'), StudyResult.PENDING)
        self.assertEqual(self.store.read(self.course)['id']['state'], 'intent')
        self.post.side_effect = requests.ConnectionError()
        self.assertIs(self.run_work('third', 'submit'), StudyResult.PENDING)
        self.assertIs(self.run_work('third', 'submit'), StudyResult.PENDING)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.store.read(self.course)['id']['state'], 'intent')
