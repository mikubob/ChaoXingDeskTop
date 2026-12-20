"""Durable chapter-quiz attempts that outlive a worker process.

A worker can be stopped (or lose its response) between sending
``addStudentWorkNew`` and learning whether the platform stored it. Records are
scoped by account + platform user + course + class, and keyed by the platform
*write* identity (the work id), because the platform stores submissions per work
rather than per chapter: the same work referenced by two chapters must share one
outcome, never produce two unknowns.

States:

* ``intent``   - 提交结果未知，阻止一切自动重发。独立新任务中，用户核对
                 后可为同一条记录授权一次写入。暂存或重交被拒都不解除原保护。
* ``accepted`` - the platform explicitly answered ``status=true``. It remembers
                 which run *lineage* accepted it, so the continuation of that
                 same run skips it while a genuinely independent start keeps its
                 historical behaviour (the platform itself decides).

A definitive rejection (``status=false``) is the only answer that proves nothing
was stored. It restores a previously accepted attempt rather than erasing that
proof, so a rejected redo cannot unlock an earlier accepted submission.

Limits that are deliberate:

* No "absent" state and no weak read-only receipt: a record list or answerable
  page is compatible with a delayed or lost write, so neither proves absence.
* Unresolved records are never evicted to make room; capacity fails closed.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .storage import atomic_write, file_lock

STATE_INTENT = 'intent'
STATE_ACCEPTED = 'accepted'
STATES = (STATE_INTENT, STATE_ACCEPTED)
FIELDS = {'workId', 'state', 'lineage', 'prevState', 'prevLineage', 'updated_at'}
MAX_RECORDS = 5000


@dataclass(frozen=True)
class QuizReview:
    blocked: str = ''
    previous: dict | None = None
    draft_only: bool = False
    unknown: bool = False


def quiz_key(account, uid, course, clazz):
    values = (account, uid, course, clazz)
    if not all(values):
        raise ValueError('章节测验身份不完整，不能记录或复核提交。')
    return hashlib.sha256(json.dumps(list(map(str, values)), ensure_ascii=False).encode('utf-8')).hexdigest()


class QuizAttemptStore:
    MAX_BYTES = 1024 * 1024

    def __init__(self, root, account, uid):
        self.root = Path(root) / 'quiz_attempts'
        self.account, self.uid = account, uid

    def path(self, course):
        key = quiz_key(self.account, self.uid, course.get('courseId', ''), course.get('clazzId', ''))
        return self.root / (key + '.json')

    def read(self, course):
        """Raise on a damaged record: an unreadable record must fail closed."""
        path = self.path(course)
        if not path.exists():
            return {}
        try:
            if path.stat().st_size > self.MAX_BYTES:
                raise ValueError
            body = json.loads(path.read_bytes().decode('utf-8'))
            if (not isinstance(body, dict) or set(body) != {'version', 'attempts'} or body['version'] != 1
                    or not isinstance(body['attempts'], list) or len(body['attempts']) > MAX_RECORDS):
                raise ValueError
            rows = {}
            for row in body['attempts']:
                if (not isinstance(row, dict) or set(row) != FIELDS or row['state'] not in STATES
                        or row['prevState'] not in ('',) + STATES
                        or any(not isinstance(row[k], str) or len(row[k]) > 256 for k in FIELDS)
                        or not row['workId'] or not row['lineage'] or not row['updated_at']):
                    raise ValueError
                rows[row['workId']] = row
            return rows
        except (OSError, ValueError, TypeError, KeyError, UnicodeError):
            raise ValueError('章节测验提交记录损坏或不可读；未重复提交，请先在平台核验。') from None

    def _write(self, path, rows):
        body = json.dumps(dict(version=1, attempts=list(rows.values())), ensure_ascii=False).encode('utf-8')
        if len(body) > self.MAX_BYTES:
            raise ValueError('章节测验记录超过容量上限，未提交任何新尝试；请先在平台核验。')
        atomic_write(path, body)

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec='seconds')

    def begin(self, course, work, lineage, *, redo=False, previous=None):
        """写入前在锁内复核。人工授权只对弹窗当时的未决记录有效。"""
        if not str(work or '') or not str(lineage or ''):
            raise ValueError('章节测验身份不完整，不能记录或复核提交。')
        work, lineage = str(work)[:256], str(lineage)[:256]
        path = self.path(course)
        with file_lock(path):
            rows = self.read(course)
            row = rows.get(work)
            if previous is not None:
                if redo or row != previous or row['state'] != STATE_INTENT or row['lineage'] == lineage:
                    return False
                # 保留更早的接受凭据，暂存或本次写入失败也不能解除防重。
                rows[work] = dict(row, lineage=lineage, updated_at=self._now())
                self._write(path, rows)
                return True
            if redo and (row is None or row['state'] != STATE_ACCEPTED or row['lineage'] != lineage):
                return False
            if row is not None and (row['state'] == STATE_INTENT or (row['lineage'] == lineage and not redo)):
                return False
            rows[work] = dict(workId=work, state=STATE_INTENT, lineage=lineage,
                              prevState=row['state'] if row else '',
                              prevLineage=row['lineage'] if row else '',
                              updated_at=self._now())
            if len(rows) > MAX_RECORDS:
                raise ValueError('章节测验待核验记录已达上限，未提交任何新尝试；请先在平台核验。')
            self._write(path, rows)
        return True

    def accept(self, course, work, lineage):
        """Record an explicit platform acceptance for this attempt."""
        work, lineage = str(work)[:256], str(lineage)[:256]
        if not work or not lineage:
            raise ValueError('章节测验身份不完整，不能记录或复核提交。')
        path = self.path(course)
        with file_lock(path):
            rows = self.read(course)
            row = rows.get(work)
            if row is None or row['state'] != STATE_INTENT or row['lineage'] != lineage:
                raise ValueError('找不到本次测验的提交意图。')
            rows[work] = dict(workId=work, state=STATE_ACCEPTED, lineage=lineage,
                              prevState='', prevLineage='', updated_at=self._now())
            if len(rows) > MAX_RECORDS:
                raise ValueError('章节测验记录已达上限；请先在平台核验。')
            self._write(path, rows)

    def reject(self, course, work, lineage):
        """Apply an explicit rejection without erasing earlier accepted proof."""
        work = str(work)[:256]
        path = self.path(course)
        with file_lock(path):
            rows = self.read(course)
            row = rows.get(work)
            if row is None or row['state'] != STATE_INTENT or row['lineage'] != lineage:
                raise ValueError('找不到本次测验的提交意图。')
            if row['prevState'] == STATE_ACCEPTED and row['prevLineage']:
                rows[work] = dict(workId=work, state=STATE_ACCEPTED, lineage=row['prevLineage'],
                                  prevState='', prevLineage='', updated_at=self._now())
            else:
                rows.pop(work)
            self._write(path, rows)


class QuizGuard:
    """Consulted by the platform adapter around the chapter-quiz POST."""

    def __init__(self, store, lineage, channel=None, *, allow_recovery=False, account_label=''):
        self.store, self.channel = store, channel
        self.lineage = lineage
        self.allow_recovery = allow_recovery
        self.account_label = account_label

    def log(self, message, level='WARNING'):
        if self.channel is not None:
            self.channel.send('log', level=level, message=str(message)[:4000])

    def review(self, course, work, chapter, count, *, submit):
        """可作答页面只用于展示核对范围，不能证明上次交卷失败。"""
        if not work or len(work) > 256:
            return QuizReview('章节测验身份不完整，无法核验上次提交结果；本轮不提交，请人工核验。')
        try:
            row = self.store.read(course).get(work)
        except ValueError as exc:
            return QuizReview(str(exc))
        if row is None:
            return QuizReview()
        if row['state'] == STATE_INTENT:
            if self.allow_recovery and self.channel is not None and row['lineage'] != self.lineage and chapter:
                choices = [dict(label='暂不处理', value='skip'),
                           dict(label='已核对未交卷，补全并暂存', value='draft')]
                if submit:
                    choices.append(dict(label='已核对未交卷，补全并提交一次', value='submit'))
                answer = self.channel.ask(
                    f"{self.account_label} · 《{course['title']}》\n{chapter}（{count} 题）\n"
                    "上次交卷结果未知。请先在学习通核对，已交卷或无法确认时选「暂不处理」。\n"
                    "重新补全会按当前设置覆盖平台草稿。交卷可能消耗一次作答机会。",
                    kind='choice', choices=choices)
                if answer == 'draft' or (submit and answer == 'submit'):
                    return QuizReview(previous=row, draft_only=answer == 'draft')
            return QuizReview('测验交卷结果未知，已暂停补全。请在学习通核对，确认未交卷后重新开始任务。', unknown=True)
        if row['lineage'] == self.lineage:
            return QuizReview('平台已接受本次测验，续跑不重复提交。请在学习通核验成绩。')
        return QuizReview()

    def start(self, course, work, *, redo, previous=None):
        """区分同轮低分重做和用户核对后的一次写入。"""
        if not work or len(work) > 256:
            raise ValueError('章节测验身份不完整，未提交；请重新读取课程。')
        if not self.lineage:
            raise ValueError('缺少本次运行的来源标识，未提交；请重新开始任务。')
        try:
            created = self.store.begin(course, work, self.lineage, redo=redo, previous=previous)
        except OSError:
            raise ValueError('无法写入测验记录，本次未发送。请检查磁盘空间和目录权限。') from None
        except ValueError as exc:
            raise ValueError(f'无法记录本次提交意图，未提交：{exc}') from None
        if not created:
            raise ValueError('该章节测验已有提交记录或缺少可重做的回执；请先在平台核验。')

    def settle(self, course, work, *, stored):
        """Apply a definitive platform answer."""
        try:
            if stored:
                self.store.accept(course, work, self.lineage)
            else:
                # An explicit rejection never erases an earlier acceptance.
                self.store.reject(course, work, self.lineage)
        except (OSError, ValueError) as exc:
            self.log(f'无法更新章节测验提交记录：{exc}')
        if not stored:
            self.log('平台已明确拒绝本次章节测验提交，记录已按原状态更新。')
