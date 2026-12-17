from enum import Enum
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from chaoxing_desktop.config import defaults, to_payload
from chaoxing_desktop.worker import real, run_tasks


class Result(Enum):
    SUCCESS = 0
    ERROR = 1
    NOT_OPEN = 2
    PENDING = 3


class OrderedChaptersTest(unittest.TestCase):
    def setUp(self):
        self.channel = SimpleNamespace(send=Mock(), control=None)
        self.config = dict(course_jobs=2, jobs=2, notopen_action='retry', retry_interval=1)

    @staticmethod
    def chapter(key, locked=True):
        return dict(id=key, title=key, serial_course=('course', 'class'), point=dict(need_unlock=locked))

    def test_worker_stops_at_pending_even_if_next_lock_disappears(self):
        course = dict(courseId='1', clazzId='2', cpi='3', title='演示课')

        def catalog(open_count):
            points = [dict(id=str(i), title=str(i), need_unlock=i > open_count, has_finished=False)
                      for i in range(1, 4)]
            return dict(hasLocked=True, points=points)

        client = Mock()
        client.login.return_value = dict(status=True)
        client.get_course_list.return_value = [course]
        client.get_course_point.side_effect = [catalog(1), catalog(2), catalog(2), catalog(2)]
        core = SimpleNamespace(create_client=Mock(return_value=client), ChapterResult=Result,
                               process_chapter=Mock(return_value=Result.PENDING))
        with patch('chaoxing_desktop.worker.load_core', return_value=core):
            real(self.channel, dict(action='run', selected=[['1', '2']], config=to_payload(defaults())))
        self.assertEqual([c.args[2]['id'] for c in core.process_chapter.call_args_list], ['1'])
        self.channel.send.assert_called_with('done', demo=False, success=0, pending=1, blocked=2, skipped=0, failed=0)

    def test_saved_quiz_holds_remaining_chapters_only_in_its_course(self):
        tasks = [self.chapter('1.4', False)]
        tasks.extend(self.chapter(str(i)) for i in range(129))
        completed = self.chapter('completed', False)
        completed['point']['has_finished'] = True
        tasks.extend([self.chapter('open', False), completed, dict(id='other')])
        process = Mock(side_effect=lambda t: Result.PENDING if t['id'] == '1.4' else Result.SUCCESS)
        verify = Mock(side_effect=lambda t: 'pending' if t['id'] == '1.4' else 'success')
        with patch('chaoxing_desktop.worker.controlled_wait') as wait:
            statuses = run_tasks(self.channel, tasks, process, self.config, Result, verify)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(statuses['1.4'], 'pending')
        self.assertEqual(list(statuses.values()).count('blocked'), 130)
        self.assertNotIn('skipped', statuses.values())
        self.assertEqual(statuses['open'], 'blocked')
        self.assertEqual(statuses['completed'], 'success')
        self.assertEqual(statuses['other'], 'success')
        wait.assert_not_called()

    def test_late_confirmation_only_rechecks_progress(self):
        tasks = [self.chapter('first', False), self.chapter('next')]
        process = Mock(return_value=Result.SUCCESS)
        verify = Mock(side_effect=['pending', 'pending', 'success', 'success'])
        with patch('chaoxing_desktop.worker.controlled_wait') as wait:
            statuses = run_tasks(self.channel, tasks, process, self.config, Result, verify)
        self.assertEqual([c.args[0]['id'] for c in process.call_args_list], ['first', 'next'])
        self.assertEqual(statuses, dict(first='success', next='success'))
        self.assertEqual(wait.call_count, 2)

    def test_delayed_unlock_retries_each_chapter_in_order(self):
        tasks = [self.chapter('first'), self.chapter('next')]
        process = Mock(side_effect=([Result.NOT_OPEN] * 4 + [Result.SUCCESS]) * 2)
        with patch('chaoxing_desktop.worker.controlled_wait'):
            statuses = run_tasks(self.channel, tasks, process, self.config, Result, lambda _: 'success')
        self.assertEqual(statuses, dict(first='success', next='success'))
        self.assertEqual([c.args[0]['id'] for c in process.call_args_list], ['first'] * 5 + ['next'] * 5)

    def test_locked_tail_not_requested_after_exhausted_retry(self):
        tasks = [self.chapter('first'), self.chapter('next')]
        process = Mock(return_value=Result.NOT_OPEN)
        with patch('chaoxing_desktop.worker.controlled_wait'):
            statuses = run_tasks(self.channel, tasks, process, self.config, Result)
        self.assertEqual(statuses, dict(first='skipped', next='blocked'))
        self.assertEqual(process.call_count, 5)

    def test_unlock_retry_does_not_wait_for_other_course(self):
        next_started = Event()
        tasks = [self.chapter('first'), self.chapter('next'), dict(id='video')]
        attempts = []

        def process(task):
            if task['id'] == 'video':
                return Result.SUCCESS if next_started.wait(2) else Result.PENDING
            if task['id'] == 'first':
                attempts.append('first')
                return Result.NOT_OPEN if len(attempts) == 1 else Result.SUCCESS
            next_started.set()
            return Result.SUCCESS

        with patch('chaoxing_desktop.worker.controlled_wait'):
            statuses = run_tasks(self.channel, tasks, process, self.config, Result)
        self.assertEqual(statuses, dict(first='processed', next='processed', video='processed'))
        self.assertEqual(len(attempts), 2)

    def test_late_confirmation_is_bounded_and_never_resubmits(self):
        tasks = [self.chapter('first', False), self.chapter('next')]
        process = Mock(return_value=Result.SUCCESS)
        verify = Mock(return_value='pending')
        with patch('chaoxing_desktop.worker.controlled_wait') as wait:
            statuses = run_tasks(self.channel, tasks, process, self.config, Result, verify)
        self.assertEqual(statuses, dict(first='pending', next='blocked'))
        process.assert_called_once()
        self.assertEqual(verify.call_count, 5)
        self.assertEqual(wait.call_count, 4)

    def test_ordinary_course_keeps_retry_and_independent_chapters(self):
        tasks = [dict(id='closed'), dict(id='open')]
        calls = []

        def process(task):
            calls.append(task['id'])
            return Result.NOT_OPEN if task['id'] == 'closed' else Result.SUCCESS

        with patch('chaoxing_desktop.worker.controlled_wait'):
            statuses = run_tasks(self.channel, tasks, process, dict(self.config, jobs=1), Result, lambda _: 'success')
        self.assertEqual(statuses, dict(closed='skipped', open='success'))
        self.assertEqual(calls, ['closed', 'open'] + ['closed'] * 4)

    def test_next_chapter_starts_after_prerequisite_without_waiting_for_other_course(self):
        unrelated_started, next_started = Event(), Event()
        confirmed = set()
        tasks = [dict(id='first', serial_course=('course', 'class')),
                 dict(id='next', serial_course=('course', 'class')),
                 dict(id='unrelated')]

        def process(task):
            key = task['id']
            if key == 'first' and not unrelated_started.wait(2):
                return Result.ERROR
            if key == 'next':
                if 'first' not in confirmed:
                    return Result.NOT_OPEN
                next_started.set()
            if key == 'unrelated':
                unrelated_started.set()
                if not next_started.wait(2):
                    return Result.ERROR
            return Result.SUCCESS

        def verify(task):
            confirmed.add(task['id'])
            return 'success'

        config = dict(course_jobs=2, jobs=2, notopen_action='retry', retry_interval=1)
        channel = SimpleNamespace(send=lambda *_args, **_values: None)
        with patch('chaoxing_desktop.worker.controlled_wait') as retry_wait:
            statuses = run_tasks(channel, tasks, process, config, Result, verify)
        self.assertEqual(statuses, dict(first='success', next='success', unrelated='success'))
        retry_wait.assert_not_called()

    def test_unopened_chapter_respects_retry_limit(self):
        channel = SimpleNamespace(send=lambda *_args, **_values: None)
        config = dict(jobs=2, notopen_action='retry', retry_interval=1)
        with patch('chaoxing_desktop.worker.controlled_wait') as retry_wait:
            statuses = run_tasks(channel, [dict(id='locked', serial_course=('course', 'class'))],
                                 lambda _: Result.NOT_OPEN, config, Result)
        self.assertEqual(statuses, dict(locked='skipped'))
        self.assertEqual(retry_wait.call_count, 4)
