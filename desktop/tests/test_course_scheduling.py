from collections import Counter
from threading import Barrier, Event, Lock
from types import SimpleNamespace
import unittest

from chaoxing_desktop.config import ConfigValidationError, parse_text, to_payload, validate
from chaoxing_desktop.control import Cancelled, ChapterResult, RunControl, checkpoint
from chaoxing_desktop.models import TaskModel
from chaoxing_desktop.worker import run_tasks


class CourseSchedulingTest(unittest.TestCase):
    def setUp(self):
        self.channel = SimpleNamespace(send=lambda *args, **kwargs: None, control=None)
        self.config = dict(course_jobs=2, jobs=1, retry_interval=0)

    @staticmethod
    def chapter(clazz, point=0):
        return dict(id=f'{clazz}:{point}', title='章节', course='同名课程', courseId='1', clazzId=str(clazz))

    def test_legacy_settings_and_invalid_values(self):
        config = parse_text('[common]\njobs=3')
        validate(config)
        self.assertEqual(to_payload(config)['common']['course_jobs'], 1)
        self.assertEqual(to_payload(config)['common']['jobs'], 3)
        for value in ('0', '9', '2.5', ''):
            config['common']['course_jobs'] = value
            with self.assertRaises(ConfigValidationError) as error:
                validate(config)
            self.assertEqual(error.exception.key, 'course_jobs')
        with self.assertRaises(ValueError):
            run_tasks(self.channel, [self.chapter(1)], None, dict(self.config, course_jobs=9), ChapterResult)

    def test_eight_classes_share_sixteen_chapter_slots(self):
        tasks = [self.chapter(i, j) for i in range(9) for j in range(3)]
        gate = Barrier(16)
        first = []
        lock = Lock()

        def process(task):
            with lock:
                wait = len(first) < 16
                if wait:
                    first.append(task['clazzId'])
            if wait:
                gate.wait(4)
            return ChapterResult.SUCCESS

        config = dict(self.config, course_jobs=8, jobs=16)
        statuses = run_tasks(self.channel, tasks, process, config, ChapterResult)
        self.assertEqual(Counter(first), {str(i): 2 for i in range(8)})
        self.assertEqual(statuses, {task['id']: 'processed' for task in tasks})

    def test_free_slot_is_filled_before_slow_course_finishes(self):
        started, filled = Event(), Event()
        tasks = [self.chapter(i) for i in range(3)]
        for task in tasks:
            task['course_data'] = dict(courseId=task.pop('courseId'), clazzId=task.pop('clazzId'))

        def process(task):
            if task['id'] == '0:0':
                started.set()
                if not filled.wait(3):
                    return ChapterResult.PENDING
            elif task['id'] == '1:0':
                started.wait(3)
            else:
                filled.set()
            return ChapterResult.SUCCESS

        statuses = run_tasks(self.channel, tasks, process, self.config, ChapterResult)
        self.assertEqual(statuses, {task['id']: 'processed' for task in tasks})

    def test_cancel_stops_both_courses_and_leaves_queue_untouched(self):
        self.channel.control = RunControl(self.channel.send)
        started = set()
        gate = Barrier(2)

        def process(task):
            started.add(task['clazzId'])
            gate.wait(3)
            self.channel.control.command(dict(command='cancel'))
            checkpoint(self.channel)

        with self.assertRaises(Cancelled):
            run_tasks(self.channel, [self.chapter(i) for i in range(3)], process, self.config, ChapterResult)
        self.assertEqual(started, {'0', '1'})

    def test_single_course_still_has_a_progress_row(self):
        model = TaskModel()
        model.reset([dict(self.chapter(1, j), status=status)
                     for j, status in enumerate(('running', 'pending', 'failed', 'success'))])
        course, = model.course_rows()
        self.assertEqual(course['title'], '同名课程')
        self.assertEqual(course['status'], 'running')
        self.assertEqual((course['pending'], course['failed'], course['confirmed']), (1, 1, 1))
        self.assertEqual(course['progress'], dict(completed=3, total=4))

    def test_course_rows_distinguish_processed_from_confirmed(self):
        model = TaskModel()
        model.reset([dict(self.chapter(i, j), status='waiting') for i in range(2) for j in range(3)])
        model.update_status('0:0', 'success')
        model.update_status('0:1', 'running')
        active, queued = model.course_rows()
        self.assertNotEqual(active['title'], queued['title'])
        self.assertEqual((active['status'], queued['status']), ('running', 'waiting'))
        model.update_status('0:1', 'pending')
        model.update_status('0:2', 'blocked')
        ended = model.course_rows()[0]
        self.assertEqual(ended['progress'], dict(completed=2, total=3))
        self.assertEqual(ended['confirmed'], 1)
        self.assertEqual(ended['status'], 'pending')
        for j in range(3):
            model.update_status(f'1:{j}', 'stopped')
        stopped = model.course_rows()[1]
        self.assertEqual(stopped['progress']['completed'], 0)
        self.assertEqual(stopped['status'], 'stopped')
        model.reset([])
        self.assertEqual(model.course_rows(), [])

    def test_unopened_prompt_identifies_course(self):
        prompts = []
        self.channel.ask = lambda text, **kwargs: prompts.append(text) or 'y'
        run_tasks(self.channel, [self.chapter(1)], lambda _: ChapterResult.NOT_OPEN,
                  dict(self.config, notopen_action='ask'), ChapterResult)
        self.assertIn('同名课程', prompts[0])
