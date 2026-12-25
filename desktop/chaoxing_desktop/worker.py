from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import re
import sys
import threading
import queue
import uuid
from .control import ChapterResult, RunControl, Cancelled, ResumeFailed, checkpoint, wait as controlled_wait
from .image_cache import profile_image_cache, remove_image_cache
from .query_result import safe_record
from .runtime_config import RuntimeConfig

from .config import MAX_CHAPTERS, MAX_COURSES, Redactor, course_key, resource_root, select_courses


_log_context = threading.local()


class Channel:
    def __init__(self, output, input_stream, redactor):
        self.output, self.input_stream, self.redactor = output, input_stream, redactor
        self.lock = threading.Lock()
        self.input_lock = threading.Lock()
        self.run_id = uuid.uuid4().hex
        self.control = None
        self.image_cache_dir = None
        self.runtime_config = None
        self._redactor_lock = threading.RLock()

    def set_redactor(self, redactor):
        with self._redactor_lock:
            self.redactor = redactor

    def redact(self, text):
        with self._redactor_lock:
            redactor = self.redactor
        return redactor(text)

    def send(self, event_type: str, **values):
        if "message" in values:
            if event_type == 'log' and getattr(_log_context, 'course', ''):
                values['message'] = f"【{_log_context.course}】{values['message']}"
            values["message"] = self.redact(str(values["message"]))
            if event_type == "log" and len(values["message"]) > 4096:
                values["message"] = values["message"][:4075] + " …[日志过长，已截断]"
        if event_type == 'question_result':
            values = safe_record(values, self.redact)
        if event_type == 'discussion_result':
            from .discussion_model import safe_record as safe_discussion
            values = dict(record=safe_discussion(values['record'], self.redact))
        if event_type in ('activity_result', 'activity_preview'):
            from .activity_model import safe_record as safe_activity
            values = dict(record=safe_activity(values['record'], self.redact))
        values.setdefault('run_id', self.run_id)
        with self.lock:
            self.output.write(json.dumps({"type": event_type, **values}, ensure_ascii=False) + "\n")
            self.output.flush()

    def enable_control(self, *, on_config_update=None, on_course_override=None):
        self.control = RunControl(self.send, on_config_update=on_config_update,
                                  on_course_override=on_course_override)
        threading.Thread(target=self.control.read, args=(self.input_stream,), daemon=True).start()

    def ask(self, prompt="", **context):
        with self.input_lock:
            request_id = uuid.uuid4().hex
            self.send("input", message=prompt, request_id=request_id, **context)
            if self.control:
                while True:
                    self.control.checkpoint()
                    try:
                        reply = self.control.replies.get(timeout=.1)
                    except queue.Empty:
                        if self.control.eof:
                            raise Cancelled()
                        continue
                    if reply.get('request_id') == request_id:
                        return str(reply.get('answer', ''))
            line = self.input_stream.readline()
            if not line:
                raise EOFError("交互已取消")
            reply = json.loads(line)
            if reply.get("cancel"):
                # Exit the whole worker: upstream catches EOFError in some manual modes.
                self.send("cancelled", message="用户取消交互，任务停止。")
                self.output.flush()
                os._exit(2)
            return str(reply.get("answer", ""))


class EventStream:
    encoding = "utf-8"
    def __init__(self, channel):
        self.channel = channel

    def write(self, text):
        if text.strip():
            self.channel.send("log", message=text.strip(), level="INFO")
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def load_core(channel):
    core_path = resource_root() / "vendor/chaoxing"
    sys.path.insert(0, str(core_path))
    # Imports and upstream print calls must never corrupt the JSON protocol.
    sys.stdout = EventStream(channel)
    sys.stderr = EventStream(channel)
    from api.logger import logger
    logger.remove()
    logger.add(lambda msg: channel.send("log", message=msg.record["message"], level=msg.record["level"].name),
               level="INFO", colorize=False, backtrace=False, diagnose=False)
    from api.cxsecret_font import validate_font_resources
    validate_font_resources()
    from . import runtime
    return runtime


def demo(channel, command):
    courses = [dict(courseId="demo-101", clazzId="01", cpi="demo", title="Python 程序设计 · 演示"),
               dict(courseId="demo-102", clazzId="02", cpi="demo", title="大学英语 · 演示"),
               dict(courseId="demo-103", clazzId="03", cpi="demo", title="信息素养 · 演示")]
    channel.send("log", message="离线演示模式：所有课程与任务均为示例，没有连接超星。", level="INFO")
    if command["action"] == "courses":
        controlled_wait(channel, .2)
        channel.send("courses", courses=courses, demo=True)
        return
    chosen = select_courses(courses, command.get("selected", []))
    tasks = [dict(id=f"{c['courseId']}:{i}", course=c["title"], title=t,
                  courseId=c["courseId"], clazzId=c["clazzId"], pointId=str(i))
             for c in chosen for i, t in enumerate(("01 · 音频学习" if c['courseId'] == 'demo-102' else "01 · 视频学习",
                                                     "02 · 阅读材料", "03 · 章节练习"))]
    resume = command.get('resume')
    retry_scope = command.get('retry_scope')
    completed = set()
    if retry_scope is not None:
        if not isinstance(retry_scope, dict) or not isinstance(retry_scope.get('targets'), list) or not retry_scope['targets']:
            raise ValueError('重试题目范围无效，请重新选择需要重试的题目。')
        wanted = {row['taskId'] for row in retry_scope['targets'] if isinstance(row, dict) and row.get('taskId')}
        tasks = [task for task in tasks if task['id'] in wanted]
    elif resume is not None:
        # Mirror the real continuation contract so the offline flow exercises
        # the same narrowing: only the retained task ids run.
        if (not isinstance(resume, dict) or set(resume) != {'tasks', 'courses', 'account', 'uid'}
                or not isinstance(resume['tasks'], list)):
            raise ValueError('续跑范围无效，请重新读取课程后手动开始。')
        wanted = {row['taskId'] for row in resume['tasks']}
        completed = {row['taskId'] for row in resume['tasks'] if row['completed']}
        if wanted:
            tasks = [task for task in tasks if task['id'] in wanted]
    channel.send("tasks", tasks=tasks)
    for task in tasks:
        if task['id'] in completed:
            channel.send("task", id=task["id"], status="success")

    runtime_config = getattr(channel, 'runtime_config', None) or RuntimeConfig(command['config'])

    def process(task):
        ck = (str(task['courseId']), str(task['clazzId']))
        channel.send("log", message=f"正在处理 {task['title']}", level="INFO")
        if task['pointId'] == '0':
            audio = task['courseId'] == 'demo-102'
            duration = 75 if audio else 120
            for position in (0, duration // 3, 2 * duration // 3, duration):
                channel.send('media', id=task['id'], name='离线演示音频' if audio else '离线演示视频',
                             kind='Audio' if audio else 'Video', duration=duration, position=position,
                             verified=position == duration)
                controlled_wait(channel, .6 / runtime_config.speed_for(ck))
        else:
            controlled_wait(channel, .6 / runtime_config.speed_for(ck))
        if '练习' in task['title']:
            from types import SimpleNamespace
            from .answers import AIError, AnswerRouter, ChoiceMatch, option_pairs
            config = runtime_config.effective_for(ck)
            demo_bank = [('演示题库', SimpleNamespace(_query=lambda q: '第二项'))]
            question = dict(id='demo-question', title='以下哪项是演示答案？', type='single', options='A.第一项\nB.第二项')
            ai = None
            if config['desktop']['manual_fallback'] == 'true':
                demo_bank = []
            elif task['courseId'] in ('demo-101', 'demo-103'):
                def bank_miss(_):
                    bank.last_query_status = 'error'
                    bank.last_query_reason = '请在言溪个人中心启用 AI 搜题。'

                def model_answer(q):
                    if task['courseId'] == 'demo-103':
                        raise AIError('image_decode', 'AI 图片无法解码或转换。')
                    return ChoiceMatch([option_pairs(q)[1]], 'letter')

                config = dict(config, ai=dict(config['ai'], vision='true', check_connection='false'),
                              desktop=dict(config['desktop'], random_fallback='true'))
                bank = SimpleNamespace(_query=bank_miss)
                demo_bank = [('言溪题库（模拟）', bank)]
                ai = SimpleNamespace(query=model_answer)
                question.update(title='求图中函数 <img src="https://formula.invalid/title.png"> 的导数。',
                                options=[f'{key}. <img src="https://formula.invalid/{key}.png">' for key in 'ABCD'])
            router = AnswerRouter(config, channel, demo_bank, ai)
            router.set_context(task_id=task['id'], work_id='demo-work', attempt=0)
            router.query_all([question])
            channel.send('discussion_result', record=dict(
                id=task['id']+':discussion', run_id=channel.run_id, task_id=task['id'],
                course=task['course'], chapter='章节讨论 · 离线演示',
                title='大学生如何在学习与实践中承担社会责任？', level='medium', source='ai',
                stage='draft', task_status='pending', elapsed_ms=0,
                reason='离线示例草稿，未调用 AI、未发布。开启真实讨论功能后按独立配置处理。',
                content='大学生可以通过扎实学习专业知识、参与社会实践与志愿服务，在具体行动中提升能力、承担责任。'))
            from .activity import ActivityGenerator, preview_context
            context = preview_context('你对本课程有什么建议？')
            local_cfg = dict(choice_strategy='random', text_strategy='fixed_good', reply_level='medium')
            answers = ActivityGenerator(AnswerRouter(runtime_config.effective_for(ck), channel)).generate(context, local_cfg)
            channel.send('activity_result', record=dict(
                id=task['id']+':activity', run_id=channel.run_id, task_id=task['id'], course=task['course'],
                chapter='混合问卷 · 离线演示', title=context.title, kind='survey', stage='draft',
                submit_status='draft', task_status='pending', elapsed_ms=0,
                reason='离线示例：随机选择 + 固定好，AI 调用 0 次，未访问课程或提交。',
                questions=context.questions, answers=answers))
        return ChapterResult.SUCCESS

    pending = [task for task in tasks if task['id'] not in completed]
    statuses = run_tasks(channel, pending, process, runtime_config, ChapterResult,
                         verify=lambda _: 'success')
    failed = sum(status == 'failed' for status in statuses.values())
    channel.send("done", success=len(tasks) - failed, failed=failed, skipped=0, pending=0, demo=True)


def run_tasks(channel, tasks, process, config, result_enum, verify=None):
    """课程按目录顺序补位，运行中支持动态调整并发上限，课程内重试与核验互不阻塞。"""
    if isinstance(config, RuntimeConfig):
        get_course_jobs = config.course_jobs
        get_jobs = config.jobs_for
        get_common = config.common_for
    else:
        limit = config.get('course_jobs', 1)
        if type(limit) is not int or not 1 <= limit <= MAX_COURSES:
            raise ValueError(f'同时处理的课程门数必须是 1–{MAX_COURSES} 的整数。')
        get_course_jobs = lambda: config.get('course_jobs', 1)
        get_jobs = lambda _key: config['jobs']
        get_common = lambda _key: config

    courses = {}
    for task in tasks:
        course = task.get('course_data', task)
        key = course_key(course) if 'courseId' in course else task.get('serial_course')
        courses.setdefault(key, []).append(task)
    if not courses:
        return {}

    course_items = list(courses.items())
    slot_lock = threading.Lock()
    active_courses = 0
    unfinished_courses = len(course_items)
    active_chapters = 0

    def try_acquire_chapter(ck, course_active):
        nonlocal active_chapters
        with slot_lock:
            course_limit = max(1, min(MAX_COURSES, int(get_course_jobs())))
            share = max(1, max(active_courses, min(course_limit, unfinished_courses)))
            desired = max(1, min(MAX_CHAPTERS, int(get_jobs(ck))))
            cap = max(1, min(desired, MAX_CHAPTERS // share))
            if course_active < cap and active_chapters < MAX_CHAPTERS:
                active_chapters += 1
                return True
            return False

    def release_chapter():
        nonlocal active_chapters
        with slot_lock:
            active_chapters = max(0, active_chapters - 1)

    def run_course(ck, chapters):
        nonlocal active_courses, unfinished_courses
        try:
            checkpoint(channel)
            _log_context.course = chapters[0].get('course', '')
            return _run_chapters(channel, chapters, process, lambda: get_common(ck), result_enum, verify,
                                 lambda course_active: try_acquire_chapter(ck, course_active), release_chapter)
        finally:
            with slot_lock:
                active_courses = max(0, active_courses - 1)
                unfinished_courses = max(0, unfinished_courses - 1)

    statuses = {}
    next_index = 0
    with ThreadPoolExecutor(max_workers=MAX_COURSES) as executor:
        futures = {}
        while True:
            checkpoint(channel)
            limit = max(1, min(MAX_COURSES, int(get_course_jobs())))
            while len(futures) < limit and next_index < len(course_items):
                ck, chapters = course_items[next_index]
                next_index += 1
                with slot_lock:
                    active_courses += 1
                try:
                    future = executor.submit(run_course, ck, chapters)
                except Exception:
                    with slot_lock:
                        active_courses = max(0, active_courses - 1)
                        unfinished_courses = max(0, unfinished_courses - 1)
                    raise
                futures[future] = ck
            if not futures:
                break
            completed, _ = wait(futures, timeout=.1, return_when=FIRST_COMPLETED)
            for future in completed:
                futures.pop(future)
                statuses.update(future.result())
    return statuses


def _run_chapters(channel, tasks, process, get_common, result_enum, verify, try_acquire, release_slot):
    """有解锁顺序的课程逐章推进，其余章节可动态并发处理。"""
    statuses = {}
    if 'serial_course' in tasks[0]:
        following = iter(tasks)
        task = next(following)
        while task is not None:
            status = _run_task(channel, task, process, get_common, result_enum, verify, 0)
            statuses[task['id']] = status
            next_task = next(following, None)
            if next_task and status in ('pending', 'failed', 'skipped'):
                next_task = _hold_chapters(channel, task, next_task, following, statuses)
            task = next_task
        return statuses

    def run_chapter_slot(task, attempt):
        try:
            return _run_task(channel, task, process, get_common, result_enum, verify, attempt)
        finally:
            release_slot()

    pending = tasks
    for attempt in range(5):
        checkpoint(channel)
        retry = []
        ready = iter(pending)
        buffered = next(ready, None)
        with ThreadPoolExecutor(max_workers=MAX_CHAPTERS) as executor:
            futures = {}
            while True:
                checkpoint(channel)
                while buffered is not None and try_acquire(len(futures)):
                    task = buffered
                    buffered = next(ready, None)
                    try:
                        future = executor.submit(run_chapter_slot, task, attempt)
                    except Exception:
                        release_slot()
                        raise
                    futures[future] = task
                if not futures:
                    if buffered is None:
                        break
                    controlled_wait(channel, .05)
                    continue
                completed, _ = wait(futures, timeout=.1, return_when=FIRST_COMPLETED)
                for future in completed:
                    task = futures.pop(future)
                    status = _verify_result(channel, task, future.result(), verify)
                    statuses[task['id']] = status
                    if status == 'retry':
                        retry.append(task)
        if not retry:
            break
        channel.send("log", message=f"等待重试 {len(retry)} 个章节（第 {attempt + 2}/5 轮）。", level="WARNING")
        controlled_wait(channel, get_common()["retry_interval"])
        pending = retry
    return statuses


def _hold_chapters(channel, task, next_task, following, statuses):
    """前章待处理时停在该章。单纯未开放时仍允许处理后面独立开放的章节。"""
    pending = statuses[task['id']] == 'pending'
    blocked = 0
    while next_task and (pending or next_task.get('point', {}).get('need_unlock')):
        checkpoint(channel)
        status = 'success' if next_task.get('point', {}).get('has_finished') else 'blocked'
        statuses[next_task['id']] = status
        channel.send('task', id=next_task['id'], status=status)
        if status == 'blocked':
            blocked += 1
        next_task = next(following, None)
    if blocked:
        channel.send('log', level='WARNING', message=(
            f"「{task['title']}」尚未确认完成，后续 {blocked} 章未开始。"
            "请处理当前章节后重新开始任务。"))
    return next_task


def _run_task(channel, task, process, get_common, result_enum, verify, attempt):
    _log_context.course = task.get('course', '')
    ordered = 'serial_course' in task
    while True:
        checkpoint(channel)
        channel.send("task", id=task["id"], status="running")
        try:
            result = process(task)
        except Exception as exc:
            channel.send("log", message=f"{task['title']}：{type(exc).__name__}: {exc}", level="ERROR")
            result = result_enum.ERROR
        status = _task_status(result, task, attempt, channel, get_common(), result_enum)
        if status == 'pending' and task.get('quiz_issue'):
            channel.send('task', id=task['id'], status=status, quiz_issue=task['quiz_issue'])
        else:
            channel.send('task', id=task['id'], status=status)
        if not ordered:
            return status
        if status != 'retry':
            break
        # 逐章解锁时只重试当前章节，不等其他课程跑完，也不消耗下一章的轮次。
        attempt += 1
        controlled_wait(channel, get_common()['retry_interval'])

    return _verify_result(channel, task, status, verify)


def _verify_result(channel, task, status, verify):
    if verify is None or status not in ('processed', 'pending'):
        return status
    checkpoint(channel)
    confirmed = verify(task)
    # 交卷后平台可能延迟更新。仅回读进度，暂存或结果未知时不重跑任务点。
    if 'serial_course' in task and status == 'processed' and confirmed == 'pending':
        channel.send('log', level='INFO', message=f"「{task['title']}」正在等待平台同步章节进度。")
        for delay in (1, 2, 4, 8):
            controlled_wait(channel, delay)
            confirmed = verify(task)
            if confirmed != 'pending':
                break
    channel.send('task', id=task['id'], status=confirmed)
    return confirmed


def _task_status(result, task, attempt, channel, config, result_enum):
    if result == result_enum.SUCCESS:
        status = "processed"
    elif getattr(result_enum, 'PENDING', None) is not None and result == result_enum.PENDING:
        status = "pending"
    elif result == result_enum.NOT_OPEN:
        action = config["notopen_action"]
        if action == "ask":
            course = f"「{task['course']}」的" if task.get('course') else ''
            answer = channel.ask(f"{course}章节「{task['title']}」未开放。", kind="choice",
                                 choices=[{"label": "跳过当前章节", "value": "y"},
                                          {"label": "停止任务", "value": "n"}])
            if answer.strip().lower() not in ("y", "yes"):
                channel.send("cancelled", message="用户停止了未开放章节的处理。")
                os._exit(2)
        if action in ("ask", "continue"):
            status = "skipped"
        elif attempt < 4:
            status = "retry"
        else:
            status = "skipped"
    elif attempt < 4:
        status = "retry"
    else:
        status = "failed"
    return status


def real(channel, command):
    checkpoint(channel)
    core = load_core(channel)
    checkpoint(channel)
    account_id = command.get('account_id')
    resume = command.get('resume')
    if resume is not None and (not isinstance(resume, dict) or not account_id
                               or resume.get('account') != account_id):
        raise ValueError('续跑账号与当前会话不一致，请重新读取原账号课程。')
    verifying = command['action'] in ('verify', 'course_progress')
    if verifying and not account_id:
        raise ValueError('只读核验需要明确的账号会话。')
    if account_id:
        from .accounts import AccountStore
        from api.cookies import configure_account
        store = AccountStore(Path(command['data_dir']))
        row = store.get(account_id)
        if not row or row['username'] != command['config']['common']['username']:
            raise ValueError('账号信息已改变，请重新选择账号。')
        if resume is not None and store.active != account_id:
            raise ValueError('续跑账号已切换，请重新读取原账号课程。')
        if resume is not None and (not row['uid'] or resume.get('uid') != row['uid']
                                   or command.get('account_uid') != row['uid']):
            raise ValueError('续跑账号的平台身份已变化，请重新读取原账号课程。')
        if verifying and (not row['uid'] or command.get('account_uid') != row['uid']):
            raise ValueError('核验身份不完整或已变化，请重新读取课程。')
        if verifying and command.get('cookie_mtime_ns') != store.cookie_path(account_id).stat().st_mtime_ns:
            raise ValueError('核验会话文件已变化，请重新读取课程。')
        configure_account(store.cookie_path(account_id), row['uid'], command['config']['common']['use_cookies'])
    common, notification_config = (command["config"][s] for s in ("common", "notification"))
    # Listing courses must not initialize paid question-bank services.
    if verifying and (not common['use_cookies'] or common['password']):
        raise ValueError('只读核验仅使用已读取课程的 Cookie 会话，请先重新读课。')
    if verifying:
        channel.send('verification_progress', phase='session', message='正在校验账号会话…', completed=0, total=0, reads=0, failures=0, elapsed_ms=0)
    runtime_config = getattr(channel, 'runtime_config', None) or RuntimeConfig(command["config"])
    cx = core.create_client(command["config"], channel,
                            courses_only=command["action"] in ('courses', 'verify', 'course_progress'),
                            runtime_config=runtime_config if command["action"] == "run" else None)
    checkpoint(channel)
    login = cx.login(login_with_cookies=common["use_cookies"])
    if not login.get("status"):
        raise RuntimeError(login.get("msg", "登录失败"))
    if account_id:
        from .accounts import cookie_uid
        from api.base import SessionManager
        from api.cookies import save_cookies
        session = SessionManager.get_session()
        uid = cookie_uid(session.cookies.get_dict())
        if not uid or (row['uid'] and row['uid'] != uid):
            raise ValueError('平台会话与当前账号不一致，请重新登录或添加为其他账号。')
        if not verifying:
            save_cookies(session)
            channel.send('session_ready', account_id=account_id, uid=uid,
                         cookie_mtime_ns=store.cookie_path(account_id).stat().st_mtime_ns)
        if command['action'] == 'run' and hasattr(cx, 'desktop_quiz_guard'):
            from .quiz_attempts import QuizAttemptStore, QuizGuard
            lineage = command.get('lineage') or uuid.uuid4().hex
            cx.desktop_quiz_guard = QuizGuard(QuizAttemptStore(command['data_dir'], account_id, uid), lineage, channel,
                                              allow_recovery=resume is None, account_label=row['label'])
    checkpoint(channel)
    if verifying:
        channel.send('verification_progress', phase='courses', message='会话已校验，正在读取课程身份…', completed=0, total=0, reads=0, failures=0, elapsed_ms=0)
    courses = list({(str(c["courseId"]), str(c["clazzId"])): c for c in cx.get_course_list()}.values())
    if command["action"] == "courses":
        channel.send("courses", courses=courses, demo=False)
        return
    if command['action'] == 'course_progress':
        from .course_progress import refresh_progress
        if command.get('selected'):
            refresh_progress(cx, channel, select_courses(courses, command['selected']))
        return
    if verifying:
        from .verification import verify_chapters
        from .task_completion import TaskCompletionCache
        verify_chapters(cx, channel, courses, command.get('targets', []),
                        completion_cache=TaskCompletionCache(command['data_dir'], account_id, uid))
        return
    chosen = select_courses(courses, command.get("selected", []))
    # A continuation may only keep the exact scope that was stopped. Every part
    # of it comes from the command, never from a fresh listing, so new items,
    # other courses or a re-read list cannot silently widen the resumed run.
    resume_scope = None
    resume_courses = []
    retry_scope = command.get('retry_scope')
    retry_targets = {}
    if retry_scope is not None:
        if resume is not None:
            raise ValueError('续跑与定向重试不能同时使用。')
        if (not isinstance(retry_scope, dict)
                or set(retry_scope) != {'targets'}
                or not isinstance(retry_scope['targets'], list)
                or not 1 <= len(retry_scope['targets']) <= 500):
            raise ValueError('重试题目范围无效，请重新选择需要重试的题目。')
        for item in retry_scope['targets']:
            if (not isinstance(item, dict)
                    or set(item) != {'taskId', 'courseId', 'clazzId', 'pointId', 'workIds'}
                    or any(not isinstance(item.get(k), str) or not 0 < len(item[k]) <= 256
                           for k in ('taskId', 'courseId', 'clazzId', 'pointId'))
                    or not isinstance(item['workIds'], list)
                    or len(item['workIds']) > 64
                    or any(not isinstance(w, str) or not 0 < len(w) <= 256 for w in item['workIds'])):
                raise ValueError('重试题目范围无效，请重新选择需要重试的题目。')
            key = (item['courseId'], item['clazzId'])
            by_point = retry_targets.setdefault(key, {})
            if item['pointId'] in by_point:
                raise ValueError('重试章节范围重复，请重新选择需要重试的题目。')
            by_point[item['pointId']] = dict(taskId=item['taskId'], workIds=list(item['workIds']))
        chosen = [course for course in chosen if course_key(course) in retry_targets]
    if resume is not None:
        if (not isinstance(resume, dict)
                or set(resume) != {'tasks', 'courses', 'account', 'uid'}
                or not isinstance(resume['tasks'], list) or len(resume['tasks']) > 10000
                or not isinstance(resume['courses'], list) or not resume['courses']
                or len(resume['courses']) > 64):
            raise ValueError('续跑范围无效，请重新读取课程后手动开始。')
        for course in resume['courses']:
            if (not isinstance(course, dict) or set(course) != {'courseId', 'clazzId', 'cpi', 'title'}
                    or any(not isinstance(course.get(k), str) or len(course[k]) > 256
                           for k in ('courseId', 'clazzId', 'cpi', 'title'))
                    or not all(course[k] for k in ('courseId', 'clazzId', 'cpi'))):
                raise ValueError('续跑课程范围无效，请重新读取课程后手动开始。')
            resume_courses.append(course)
        if len({(c['courseId'], c['clazzId']) for c in resume_courses}) != len(resume_courses):
            raise ValueError('续跑课程范围重复，请重新读取课程后手动开始。')
        resume_scope = {}
        for row in resume['tasks']:
            if (not isinstance(row, dict)
                    or set(row) != {'taskId', 'courseId', 'clazzId', 'pointId', 'jobs', 'scanned', 'completed'}
                    or any(not isinstance(row.get(k), str) or not 0 < len(row[k]) <= 256
                           for k in ('taskId', 'courseId', 'clazzId', 'pointId'))
                    or type(row['scanned']) is not bool
                    or type(row['completed']) is not bool
                    or not isinstance(row['jobs'], list)):
                raise ValueError('续跑任务点范围无效，请重新读取课程后手动开始。')
            key = (row['courseId'], row['clazzId'])
            # The task id encodes course, class, chapter and its list position;
            # a mismatched pair would otherwise address a different chapter.
            head = f"{row['courseId']}:{row['clazzId']}:{row['pointId']}:"
            if not row['taskId'].startswith(head):
                raise ValueError('续跑任务点标识与课程或章节不符，请重新读取课程后手动开始。')
            jobs = []
            for job in row['jobs']:
                if (not isinstance(job, list) or len(job) != 3
                        or any(not isinstance(v, str) or len(v) > 256 for v in job)):
                    raise ValueError('续跑任务点范围无效，请重新读取课程后手动开始。')
                jobs.append(tuple(job))
            scope = resume_scope.setdefault(key, {})
            if row['pointId'] in scope:
                raise ValueError('续跑范围包含重复章节，请重新读取课程后手动开始。')
            scope[row['pointId']] = dict(jobs=jobs, scanned=row['scanned'], completed=row['completed'])
        # Every course in the frozen scope must still be a live course with the
        # same class context; a vanished or re-classed course is not resumable.
        live = {course_key(course): course for course in chosen}
        wanted = {(c['courseId'], c['clazzId']) for c in resume_courses}
        if wanted - set(live):
            raise ValueError('续跑的课程不在当前已读取课程中，请重新读取原账号课程。')
        for course in resume_courses:
            current = live[(course['courseId'], course['clazzId'])]
            if str(current.get('cpi', '')) != course['cpi']:
                raise ValueError('续跑课程的班级上下文（cpi）已变化，请重新读取课程后手动开始。')
        if set(resume_scope) - wanted:
            raise ValueError('续跑任务点不在所保留的课程范围内，请重新读取课程后手动开始。')
        chosen = [course for course in chosen
                  if (str(course['courseId']), str(course['clazzId'])) in wanted]
    selected_courses = list(chosen)
    from .course_progress import progress_identity, send_progress
    from .task_completion import TaskCompletionCache
    completion_cache = TaskCompletionCache(command["data_dir"], account_id, uid) if account_id else None
    ignore_completion_cache = common.get('ignore_completion_cache', False)
    if resume_scope is not None and ignore_completion_cache:
        # A continuation always honours the completion cache: re-checking and
        # reprocessing every confirmed chapter would be a new, wider run.
        ignore_completion_cache = False
        channel.send('log', level='WARNING',
                     message='续跑固定使用任务完成缓存；本次未按“忽略完成缓存”重新检查。')
    cached_ids = set()
    if channel.control:
        def check_resumed_session():
            for course in chosen:
                result = cx.get_course_point(course['courseId'], course['clazzId'], course['cpi'])
                if not isinstance(result, dict) or not isinstance(result.get('points'), list):
                    raise ValueError('无法复核课程会话')
        channel.control.resume_check = check_resumed_session
    tasks = []
    tasks_by_course = {}
    for course in chosen:
        checkpoint(channel)
        course_tasks = []
        tasks_by_course[(str(course["courseId"]), str(course["clazzId"]))] = course_tasks
        channel.send('course_progress_loading', **progress_identity(course))
        catalog = cx.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
        points = catalog['points']
        completed = completion_cache.read(course) if completion_cache else {}
        try:
            send_progress(channel, course, points)
        except ValueError:
            channel.send('course_progress_failed', **progress_identity(course))
        wanted = resume_scope.get(course_key(course), {}) if resume_scope else None
        wanted_retry = retry_targets.get(course_key(course)) if retry_scope is not None else None
        if wanted is not None:
            if set(wanted) - {str(point['id']) for point in points}:
                raise ValueError('续跑的原章节已不在该课程中（可能班级或章节已变化），未启动任何任务；'
                                 '请重新读取课程后手动开始。')
        for i, point in enumerate(points):
            if wanted_retry is not None:
                target = wanted_retry.get(str(point['id']))
                if target is None:
                    continue
                task = dict(id=target['taskId'], title=point["title"], course=course["title"],
                            course_data=course, point=point)
                if target['workIds']:
                    task['retry_work_ids'] = list(target['workIds'])
                tasks.append(task)
                course_tasks.append(task)
                continue
            if wanted is not None and str(point['id']) not in wanted:
                # Newly discovered chapters and other courses stay out of a
                # resumed run, even when the platform list grew since the stop.
                continue
            task = dict(id=f"{course['courseId']}:{course['clazzId']}:{point['id']}:{i}",
                        title=point["title"], course=course["title"], course_data=course, point=point)
            if catalog.get('hasLocked'):
                task['serial_course'] = course_key(course)
            if wanted is not None:
                scope = wanted[str(point['id'])]
                # Only chapters actually scanned before the stop constrain the
                # job set; unscanned ones are discovered as in a normal run.
                task['resume_jobs'] = scope['jobs'] if scope['scanned'] else None
            tasks.append(task)
            course_tasks.append(task)
            # A continuation always honours the cache (forced above); a normal
            # run keeps the existing "ignore completed" switch.
            if ((wanted is not None and scope['completed'])
                    or (not ignore_completion_cache and str(point['id']) in completed)
                    or (resume is not None and point.get('has_finished') is True)):
                cached_ids.add(task['id'])
    if retry_scope is not None and not tasks:
        raise ValueError('未在当前课程中找到所选题目对应的章节，请重新读取课程后再试。')
    chosen = [course for course in chosen
              if any(t['id'] not in cached_ids
                     for t in tasks_by_course[(str(course['courseId']), str(course['clazzId']))])]
    channel.send("tasks", tasks=[dict({k: t[k] for k in ("id", "title", "course")},
                                    courseId=str(t['course_data']['courseId']),
                                    clazzId=str(t['course_data']['clazzId']), pointId=str(t['point']['id'])) for t in tasks])
    for task in tasks:
        if task['id'] in cached_ids:
            channel.send('task', id=task['id'], status='success')

    def remember_result(task, confirmed):
        if completion_cache:
            try:
                if confirmed:
                    completion_cache.save(task['course_data'], task['point'])
                elif ignore_completion_cache:
                    completion_cache.remove(task['course_data'], task['point']['id'])
            except (OSError, ValueError) as exc:
                channel.send('log', level='WARNING', message=f"无法更新任务完成缓存：{exc}")

    def verify_task(task):
        # Accept each chapter immediately after processing; saving answers alone
        # is not proof of completion, even when the runner reports success.
        course = task['course_data']
        channel.send('course_progress_loading', **progress_identity(course))
        try:
            points = cx.get_course_point(course["courseId"], course["clazzId"], course["cpi"])["points"]
            if 'serial_course' in task:
                # 同一课程串行执行，后续章节按最新目录判断是否已解锁。
                catalog = {str(p['id']): p for p in points}
                for item in tasks_by_course[task['serial_course']]:
                    latest = catalog.get(str(item['point']['id']))
                    if latest is not None:
                        item['point']['need_unlock'] = latest.get('need_unlock', False)
                        item['point']['has_finished'] = latest.get('has_finished', False)
            try:
                send_progress(channel, course, points)
            except ValueError:
                channel.send('course_progress_failed', **progress_identity(course))
            confirmed = any(str(p['id']) == str(task['point']['id']) and p.get('has_finished') is True
                            for p in points)
            if not confirmed and ignore_completion_cache:
                remember_result(task, False)
        except Exception as exc:
            channel.send('course_progress_failed', **progress_identity(course))
            channel.send("log", message=f"无法核验章节进度：{exc}", level="WARNING")
            confirmed = False
        checkpoint(channel)
        if confirmed:
            remember_result(task, True)
        return 'success' if confirmed else 'pending'

    def run_chapter(task):
        options = {}
        if task.get('retry_work_ids') is not None:
            options['allowed_work_ids'] = task['retry_work_ids']
        elif task.get('resume_jobs') is not None:
            options['allowed_jobs'] = task['resume_jobs']
        ck = course_key(task["course_data"])
        result = core.process_chapter(cx, task["course_data"], task["point"], runtime_config.speed_for(ck), task['id'], **options)
        task['quiz_issue'] = getattr(getattr(cx, 'desktop_media_context', None), 'quiz_issue', None)
        return result

    statuses = run_tasks(channel, [t for t in tasks if t['id'] not in cached_ids],
                         run_chapter, runtime_config, core.ChapterResult, verify=verify_task)
    statuses.update({task_id: 'success' for task_id in cached_ids})
    # Retain the final read for media whose platform confirmation arrives late.
    for course in chosen:
        checkpoint(channel)
        channel.send('course_progress_loading', **progress_identity(course))
        try:
            points = cx.get_course_point(course["courseId"], course["clazzId"], course["cpi"])["points"]
            try:
                send_progress(channel, course, points)
            except ValueError:
                channel.send('course_progress_failed', **progress_identity(course))
            finished = {str(p["id"]): p.get("has_finished") is True for p in points}
            if ignore_completion_cache:
                for task in tasks_by_course[(str(course['courseId']), str(course['clazzId']))]:
                    if not finished.get(str(task['point']['id']), False):
                        remember_result(task, False)
        except Exception as exc:
            channel.send('course_progress_failed', **progress_identity(course))
            channel.send("log", message=f"无法核验章节进度：{exc}", level="WARNING")
            finished = {}
        for task in tasks_by_course[(str(course["courseId"]), str(course["clazzId"]))]:
            if statuses[task["id"]] in ("processed", "pending"):
                status = "success" if finished.get(str(task["point"]["id"]), False) else "pending"
                if status == 'success':
                    remember_result(task, True)
                statuses[task["id"]] = status
                channel.send("task", id=task["id"], status=status)
    learning_count_courses = [
        (course, runtime_config.common_for(course_key(course)))
        for course in selected_courses
        if runtime_config.common_for(course_key(course)).get("add_learning_count")
    ]
    if learning_count_courses and resume_scope is None and retry_scope is None:
        # Appending learning counts walks every chapter of the course, which
        # would touch confirmed and new chapters outside the stopped scope.
        channel.send("log", message="开始执行章节学习次数追加。", level="INFO")
        for course, course_common in learning_count_courses:
            if any(statuses[t['id']] == 'blocked' for t in tasks_by_course[course_key(course)]):
                channel.send('log', level='INFO', message=f"「{course['title']}」有章节等待前章完成，本轮不追加学习次数。")
                continue
            core.increase_learning_count_for_course(cx, course, course_common)
    elif learning_count_courses and retry_scope is not None:
        channel.send('log', level='INFO', message='定向重试不执行整课学习次数追加。')
    elif learning_count_courses:
        channel.send('log', level='WARNING', message='续跑不执行整课学习次数追加；如需追加请手动新开一轮。')
    counts = {s: list(statuses.values()).count(s) for s in ("success", "failed", "skipped", "pending", "blocked")}
    checkpoint(channel)
    latest_notification = runtime_config.effective_global().get("notification", {})
    if latest_notification.get("provider"):
        notification = core.Notification()
        notification.config_set(latest_notification)
        notification = notification.get_notification_from_config()
        notification.init_notification()
        try:
            notification.send(f"超星桌面版任务结束：{counts}")
        except Exception as exc:
            channel.send("log", message=f"外部通知发送失败：{exc}", level="WARNING")
    channel.send("done", **counts, demo=False)


def main() -> int:
    output, input_stream = sys.stdout, sys.stdin
    if output is None or input_stream is None:
        return 1
    for stream in (output, input_stream):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    command = json.loads(input_stream.readline())
    channel = Channel(output, input_stream, Redactor(command.get("config", {})))
    channel.run_id = str(command.get("run_id") or channel.run_id)
    if command.get("action") == "run" and isinstance(command.get("config"), dict):
        runtime_config = RuntimeConfig(command["config"])
        channel.runtime_config = runtime_config

        def on_config_update(new_config):
            if not isinstance(new_config, dict):
                return
            changed = runtime_config.update_global(new_config)
            channel.set_redactor(channel.redactor.merged(runtime_config.effective_global()))
            ai_usage = vars(channel).get('ai_usage')
            if ai_usage is not None and isinstance(new_config.get('ai'), dict):
                ai_usage.update_limits(new_config['ai'].get('request_limit', '0'),
                                       new_config['ai'].get('token_warning', '0'))
            if changed:
                preview = '、'.join(changed[:5]) + (' 等' if len(changed) > 5 else '')
                channel.send('log', level='INFO', message=f'运行配置已实时更新：{preview}。')

        def on_course_override(course_id, clazz_id, overrides):
            count = runtime_config.set_course_override(course_id, clazz_id, overrides)
            if count:
                channel.send('log', level='INFO', message=f'课程 {course_id}/{clazz_id} 已应用 {count} 项本次临时运行配置。')
            else:
                channel.send('log', level='INFO', message=f'课程 {course_id}/{clazz_id} 临时运行配置已恢复跟随全局。')

        channel.enable_control(on_config_update=on_config_update, on_course_override=on_course_override)
    else:
        channel.enable_control()
    try:
        path = Path(command["data_dir"]).resolve()
        path.mkdir(parents=True, exist_ok=True)
        os.chdir(path)
        if command.get('action') == 'run' and re.fullmatch(r'[0-9a-f]{32}', str(command.get('run_id', ''))):
            directory = profile_image_cache(path) / channel.run_id
            if directory.is_dir() and directory.resolve() == directory:
                channel.image_cache_dir = directory
        if command.get("action") == "probe":
            load_core(channel)
            # 直接走课程请求的 TLS 初始化路径，离线发现冻结包遗漏的证书文件。
            from requests.certs import where
            from urllib3.util.ssl_ import create_urllib3_context
            create_urllib3_context().load_verify_locations(cafile=where())
            from api.cxsecret_font import fonthash_dao
            # Exercise the packaged v2 helper and Qt image codec without any
            # credential or network request (the worker has no QApplication).
            import base64
            from PySide6.QtCore import QBuffer, QIODevice
            from PySide6.QtGui import QImage
            from .bank_question import ImageEncoder, yanxi_environment
            picture = QImage(1, 1, QImage.Format.Format_RGB32)
            picture.fill(0xFFFFFF)
            stream = QBuffer()
            stream.open(QIODevice.OpenModeFlag.WriteOnly)
            if not picture.save(stream, 'PNG'):
                raise RuntimeError('PNG 编码器不可用')
            source = 'data:image/png;base64,' + base64.b64encode(bytes(stream.data())).decode('ascii')
            encoder = ImageEncoder()
            env = yanxi_environment(dict(title='1+1=?', options='a.1 b.2'), encoder)
            if env['options'] != '1\n2' or env['suggestion_title'] or not encoder.encode(source).startswith('data:image/png;base64,'):
                raise RuntimeError('题库 v2 参数或图片编码检查失败')
            from .matching import match_choices
            match = match_choices('需求牵引#\n改革攻坚#', [('A', '需求牵引'), ('B', '改革攻坚')], 'multiple')
            if match is None or {key for key, _ in match.pairs} != {'A', 'B'}:
                raise RuntimeError('相似匹配模块检查失败')
            quantity = match_choices('1万亿元', [('A', '10000亿元'), ('B', '8000亿元')], 'single')
            if quantity is None or quantity.pairs[0][0] != 'A':
                raise RuntimeError('数值单位匹配检查失败')
            from types import SimpleNamespace
            from .answers import AnswerRouter
            from .config import defaults, to_payload
            review_config = to_payload(defaults())
            review_config['matching']['bank_review_policy'] = 'ai_dependent'
            policy_router = AnswerRouter(review_config, SimpleNamespace(send=lambda *args, **kwargs: None))
            review_question = dict(title='2026年产业占比', type='single', options='A.70%\nB.80%')
            review_bank = SimpleNamespace(last_result_question='2025年产业占比')
            if policy_router.normalize_bank_answer('80%', review_question, review_bank) != '80%':
                raise RuntimeError('AI 关闭时的题库审核策略检查失败')
            review_config['ai']['enabled'] = 'true'
            if policy_router.normalize_bank_answer('80%', review_question, review_bank) is not None:
                raise RuntimeError('AI 开启时的题库审核策略检查失败')
            # Exercise the actual frozen OCR model and native ONNX runtime,
            # not just import availability or developer-environment packages.
            import io
            from PIL import Image, ImageDraw, ImageFont
            from api.captcha import ocr_init
            captcha = Image.new('RGB', (160, 54), 'white')
            ImageDraw.Draw(captcha).text((8, 6), '1234', font=ImageFont.load_default(size=32), fill='black')
            captcha_bytes = io.BytesIO()
            captcha.save(captcha_bytes, format='PNG')
            ocr = ocr_init()
            if ocr is None or ocr.classification(captcha_bytes.getvalue()).strip() != '1234':
                raise RuntimeError('验证码识别模型或运行库检查失败')
            from .diagnostics import offline_check
            offline_check()
            from api.discussion import DiscussionAdapter
            from .discussion import DiscussionGenerator
            from .discussion_store import topic_key
            if (DiscussionGenerator(policy_router).generate('离线讨论检查', '', 'fixed_good', ()) != '好'
                    or len(topic_key('probe', 'course', 'class', 'space', 'topic')) != 64
                    or not callable(DiscussionAdapter.publish_once)):
                raise RuntimeError('讨论生成、存储或平台适配模块检查失败')
            from api.activity import ActivityAdapter
            from .activity import ActivityGenerator, preview_context
            from .activity_store import activity_key
            local_answers = ActivityGenerator(policy_router).generate(preview_context('离线问卷检查'),
                dict(choice_strategy='random', text_strategy='fixed_good', reply_level='medium'))
            if (local_answers[-1]['text'] != '好' or not all(a['valid'] for a in local_answers)
                    or len(activity_key('probe', 'course', 'class', 'space', 'activity')) != 64
                    or not callable(ActivityAdapter.submit_once)):
                raise RuntimeError('活动生成、存储或平台适配模块检查失败')
            channel.send("probe", ocs_ready=True, tls_ready=True, message="HTTPS、核心、字体资源、题库 v2 参数、图片编码及验证码识别正常",
                         font_entries=len(fonthash_dao.char_map), bank_protocol='v2-text-and-images',
                         matching_ready=True, captcha_ready=True, review_policy_ready=True, discussion_ready=True, activity_ready=True)
        elif command.get('action') == 'check_bank':
            load_core(channel)
            from .answers import build_answers
            from .query_result import query_bank, STATE_TEXT
            router = build_answers(command['config'], channel)
            if not router.banks:
                raise ValueError('题库初始化失败，请检查配置')
            name, bank = router.banks[0]
            bank.control = channel.control
            bank.budget_check = lambda: router.consume_budget(('connection-check', name))
            result = query_bank(name, bank, dict(title='1+1=？', type='single', options='A.1\nB.2'))
            channel.send('bank_check', ok=result.status in ('hit', 'miss'),
                         message='真实连接检查：' + STATE_TEXT[result.status] + '；不代表后续命中率或答案正确率。')
        elif command.get("action") == "check_ai":
            from .answers import AIClient
            ai = AIClient(command['config']['ai'])
            ai.attach_channel(channel)
            ai.check_connection()
            channel.send("ai_check")
        elif command.get('action') == 'discussion_preview':
            from .answers import AnswerRouter, AIClient
            from .discussion import DiscussionGenerator
            cfg = command['config']
            ai = AIClient(cfg['ai']) if cfg['ai']['enabled'] == 'true' else None
            router = AnswerRouter(cfg, channel, ai=ai)
            content = DiscussionGenerator(router).generate(str(command.get('topic', '')),
                '', cfg['discussion']['reply_level'], ('preview',))
            channel.send('discussion_preview', content=channel.redactor(content),
                         level=cfg['discussion']['reply_level'])
        elif command.get('action') == 'activity_preview':
            load_core(channel)
            from .answers import AnswerRouter, AIClient
            from .activity import ActivityGenerator, preview_context
            cfg = command['config']
            local = cfg['activity']['choice_strategy'] == 'random' and cfg['activity']['text_strategy'] == 'fixed_good'
            ai = AIClient(cfg['ai']) if not local and cfg['ai']['enabled'] == 'true' else None
            context = preview_context(str(command.get('topic', '')))
            answers = ActivityGenerator(AnswerRouter(cfg, channel, ai=ai)).generate(context, cfg['activity'])
            channel.send('activity_preview', record=dict(id='preview', run_id=channel.run_id, task_id='', course='', chapter='',
                         title=context.title, kind='survey', stage='draft', submit_status='draft', task_status='pending',
                         reason='示例预览，不读取课程、不提交、不写入生产去重记录。', elapsed_ms=0,
                         questions=context.questions, answers=answers))
        elif command.get("demo"):
            demo(channel, command)
        else:
            real(channel, command)
        return 0
    except ResumeFailed:
        channel.send("error", message="恢复前无法核验平台会话，任务已停止；请重新登录后再开始。")
        return 1
    except Cancelled:
        if channel.control and channel.control.resume_failed:
            channel.send("error", message="恢复前无法核验平台会话，任务已停止；请重新登录后再开始。")
            return 1
        channel.send("cancelled", message="任务已停止；已送达平台的请求不会撤销。")
        return 2
    except Exception as exc:
        channel.send("error", message=f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        remove_image_cache(channel.image_cache_dir)
