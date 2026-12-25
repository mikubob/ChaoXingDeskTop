from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from chaoxing_desktop.answers import AIClient, AnswerRouter, build_answers
from chaoxing_desktop.config import ConfigValidationError, defaults, to_payload
from chaoxing_desktop.control import ChapterResult, RunControl
from chaoxing_desktop.runtime_config import (
    RuntimeConfig,
    count_overrides,
    format_override_summary,
    is_hot_editable,
    normalize_course_overrides,
)
from chaoxing_desktop.worker import run_tasks
from chaoxing_desktop.workbench_backend import WorkbenchBackend


class RuntimeConfigCoreTest(unittest.TestCase):
    def test_precedence_and_locked_fields(self):
        base = to_payload(defaults())
        base["common"]["username"] = "user-a"
        base["common"]["password"] = "secret-a"
        base["common"]["ignore_completion_cache"] = False
        rt = RuntimeConfig(base)

        updated = to_payload(defaults())
        updated["common"]["username"] = "hijacked"
        updated["common"]["password"] = "hijacked"
        updated["common"]["ignore_completion_cache"] = True
        updated["common"]["speed"] = 1.8
        updated["tiku"]["submit"] = "true"
        changed = rt.update_global(updated)

        self.assertIn("视频倍速", changed)
        self.assertIn("全部题目填完后自动提交", changed)
        eff = rt.effective_global()
        self.assertEqual(eff["common"]["username"], "user-a")
        self.assertEqual(eff["common"]["password"], "secret-a")
        self.assertFalse(eff["common"]["ignore_completion_cache"])
        self.assertEqual(rt.speed_for(("c1", "z1")), 1.8)
        self.assertEqual(eff["tiku"]["submit"], "true")

        count = rt.set_course_override("c1", "z1", {"common": {"speed": 1.25}, "tiku": {"submit": "false"}})
        self.assertEqual(count, 2)
        self.assertEqual(rt.speed_for(("c1", "z1")), 1.25)
        self.assertEqual(rt.speed_for(("c2", "z2")), 1.8)
        self.assertEqual(rt.effective_for(("c1", "z1"))["tiku"]["submit"], "false")
        self.assertEqual(rt.effective_for(("c2", "z2"))["tiku"]["submit"], "true")

        # 清除单课覆盖后应立即恢复跟随最新全局配置
        self.assertEqual(rt.set_course_override("c1", "z1", {}), 0)
        self.assertEqual(rt.speed_for(("c1", "z1")), 1.8)
        self.assertEqual(rt.effective_for(("c1", "z1"))["tiku"]["submit"], "true")

    def test_normalize_course_overrides_validation(self):
        cfg = defaults()
        cleaned, typed = normalize_course_overrides(
            cfg,
            {"common": {"speed": "1.5", "jobs": "3"}, "tiku": {"submit": "true"}},
            check_services=False,
        )
        self.assertEqual(cleaned, {"common": {"speed": "1.5", "jobs": "3"}, "tiku": {"submit": "true"}})
        self.assertEqual(typed["common"]["speed"], 1.5)
        self.assertEqual(typed["common"]["jobs"], 3)
        self.assertEqual(typed["tiku"]["submit"], "true")
        self.assertEqual(count_overrides(cleaned), 3)
        self.assertIn("视频倍速：1.5", format_override_summary(cleaned))

        # 超出范围被拒绝
        with self.assertRaises(ConfigValidationError):
            normalize_course_overrides(cfg, {"common": {"speed": "3.0"}})

        # 不允许单课覆盖的字段被拒绝
        with self.assertRaises(ValueError):
            normalize_course_overrides(cfg, {"common": {"username": "other"}})

        # 开启 AI 但全局未配置 AI 凭据时，在真实模式下被拒绝
        with self.assertRaises(ConfigValidationError):
            normalize_course_overrides(cfg, {"ai": {"enabled": "true"}}, check_services=True)

    def test_dynamic_course_jobs_increase_starts_queued_course_immediately(self):
        base = to_payload(defaults())
        base["common"]["course_jobs"] = 1
        base["common"]["jobs"] = 1
        rt = RuntimeConfig(base)
        channel = SimpleNamespace(send=lambda *args, **kwargs: None, control=None)
        tasks = [
            dict(id="c1:0", title="第1章", course="课1", courseId="c1", clazzId="z1"),
            dict(id="c2:0", title="第1章", course="课2", courseId="c2", clazzId="z2"),
        ]
        c1_started = Event()
        c2_started = Event()

        def process(task):
            if task["courseId"] == "c1":
                c1_started.set()
                # 等待 c2 在 c1 尚未结束时并发启动
                if not c2_started.wait(3):
                    return ChapterResult.ERROR
            else:
                c2_started.set()
            return ChapterResult.SUCCESS

        def bump():
            c1_started.wait(3)
            nxt = rt.effective_global()
            nxt["common"]["course_jobs"] = 2
            rt.update_global(nxt)

        with ThreadPoolExecutor(max_workers=1) as helper:
            fut = helper.submit(bump)
            statuses = run_tasks(channel, tasks, process, rt, ChapterResult)
            fut.result()

        self.assertTrue(c2_started.is_set())
        self.assertEqual(statuses, {"c1:0": "processed", "c2:0": "processed"})

    def test_dynamic_per_course_jobs_override_expands_chapter_slots(self):
        base = to_payload(defaults())
        base["common"]["course_jobs"] = 1
        base["common"]["jobs"] = 1
        rt = RuntimeConfig(base)
        channel = SimpleNamespace(send=lambda *args, **kwargs: None, control=None)
        tasks = [
            dict(id="c1:0", title="第1章", course="课1", courseId="c1", clazzId="z1"),
            dict(id="c1:1", title="第2章", course="课1", courseId="c1", clazzId="z1"),
        ]
        first_started = Event()
        second_started = Event()

        def process(task):
            if task["id"] == "c1:0":
                first_started.set()
                if not second_started.wait(3):
                    return ChapterResult.ERROR
            else:
                second_started.set()
            return ChapterResult.SUCCESS

        def bump_course_jobs():
            first_started.wait(3)
            rt.set_course_override("c1", "z1", {"common": {"jobs": 2}})

        with ThreadPoolExecutor(max_workers=1) as helper:
            fut = helper.submit(bump_course_jobs)
            statuses = run_tasks(channel, tasks, process, rt, ChapterResult)
            fut.result()

        self.assertTrue(second_started.is_set())
        self.assertEqual(statuses, {"c1:0": "processed", "c1:1": "processed"})

    def test_run_control_dispatches_update_and_override_commands(self):
        events = []
        base = to_payload(defaults())
        rt = RuntimeConfig(base)
        control = RunControl(
            lambda kind, **kw: events.append((kind, kw)),
            on_config_update=rt.update_global,
            on_course_override=rt.set_course_override,
        )
        nxt = to_payload(defaults())
        nxt["common"]["speed"] = 1.75
        control.command({"command": "update_config", "config": nxt})
        self.assertEqual(rt.speed_for(("c1", "z1")), 1.75)

        control.command({
            "command": "set_course_override",
            "courseId": "c1",
            "clazzId": "z1",
            "overrides": {"common": {"speed": 1.2}},
        })
        self.assertEqual(rt.speed_for(("c1", "z1")), 1.2)
        self.assertEqual(rt.speed_for(("c2", "z2")), 1.75)

    def test_answer_router_apply_effective_config_preserves_and_rebuilds_ai(self):
        cfg = defaults()
        cfg["ai"]["enabled"] = "true"
        cfg["ai"]["endpoint"] = "https://example.invalid/v1"
        cfg["ai"]["key"] = "sk-test-1"
        cfg["ai"]["model"] = "model-a"
        cfg["ai"]["request_limit"] = "5"
        channel = SimpleNamespace(send=Mock(), control=None)
        router = build_answers(to_payload(cfg), channel)
        first_ai = router.ai
        self.assertIsInstance(first_ai, AIClient)
        self.assertFalse(router.SUBMIT)

        # 单课关闭 AI 并开启自动提交
        course_a = to_payload(cfg)
        course_a["ai"]["enabled"] = "false"
        course_a["tiku"]["submit"] = "true"
        router.apply_effective_config(course_a)
        self.assertIsNone(router.ai)
        self.assertTrue(router.SUBMIT)

        # 切回开启 AI 且连接参数未变，应复用同一个 AIClient 实例并更新限额
        course_b = to_payload(cfg)
        course_b["ai"]["request_limit"] = "12"
        router.apply_effective_config(course_b)
        self.assertIs(router.ai, first_ai)
        self.assertEqual(router.ai.usage.limit, 12)
        self.assertFalse(router.SUBMIT)

        # 切换模型时应重建 AIClient 并重置可用性状态
        router.checked_ai = True
        router.ai_unavailable = "old error"
        switched = to_payload(cfg)
        switched["ai"]["model"] = "model-b"
        router.apply_effective_config(switched)
        self.assertIsNot(router.ai, first_ai)
        self.assertEqual(router.ai.config["model"], "model-b")
        self.assertFalse(router.checked_ai)
        self.assertEqual(router.ai_unavailable, "")

    def test_study_video_uses_dynamic_speed_getter(self):
        vendor = Path(__file__).resolve().parents[1] / "vendor" / "chaoxing"
        if str(vendor) not in sys.path:
            sys.path.insert(0, str(vendor))
        from api.base import Account, Chaoxing, StudyResult

        client = Chaoxing(account=Account("u", "p"))
        client._load_media_status = Mock(return_value={"dtoken": "tok", "duration": 100})
        reported_positions = []

        def fake_report(_session, _course, _job, _info, _dtoken, _dur, play_time, _type, headers=None, _isdrag=3):
            reported_positions.append(play_time)
            return (play_time >= 100, 200)

        client.video_progress_log = fake_report
        speed_state = {"value": 1.0}
        now = {"t": 0.0}

        def fake_monotonic():
            return now["t"]

        def fake_wait(_owner, _seconds, cancel_only=False):
            now["t"] += 30.0
            # 第一轮上报后把倍速从 1.0 动态提高到 2.0
            if len(reported_positions) >= 1:
                speed_state["value"] = 2.0

        with patch("api.base.time.monotonic", side_effect=fake_monotonic), \
             patch("api.base.controlled_wait", side_effect=fake_wait):
            res = client.study_video(
                {"courseId": "1", "clazzId": "2"},
                {"name": "示例视频", "playTime": 0},
                {"reportTimeInterval": 30},
                _speed=1.0,
                speed_getter=lambda: speed_state["value"],
            )

        self.assertEqual(res, StudyResult.SUCCESS)
        # 0s 初始上报 -> 30s * 2.0 = 60s -> 再 30s * 2.0 = 100s（截断到 duration）
        self.assertEqual(reported_positions, [0, 60, 100])

    def test_redactor_merged_preserves_rotated_secrets(self):
        from chaoxing_desktop.config import Redactor

        cfg1 = to_payload(defaults())
        cfg1["ai"]["key"] = "sk-old-secret-111"
        r1 = Redactor(cfg1)

        cfg2 = to_payload(defaults())
        cfg2["ai"]["key"] = "sk-new-secret-222"
        r2 = r1.merged(cfg2)

        text = r2("old=sk-old-secret-111 new=sk-new-secret-222")
        self.assertNotIn("sk-old-secret-111", text)
        self.assertNotIn("sk-new-secret-222", text)

    def test_controller_buffers_live_commands_until_started(self):
        from chaoxing_desktop.controller import Controller

        ctrl = Controller()
        written = []
        ctrl.process = SimpleNamespace(write=written.append)
        ctrl.active = True
        ctrl._started = False
        ctrl.payload = {"action": "run", "config": {"common": {"speed": 1.0}}}

        ctrl.update_config({"common": {"speed": 1.5}})
        ctrl.set_course_override("c1", "z1", {"common": {"speed": 2.0}})
        self.assertEqual(written, [])

        ctrl.on_started()
        frames = [json.loads(raw.decode("utf-8")) for raw in written]
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0]["action"], "run")
        self.assertEqual(frames[1]["command"], "update_config")
        self.assertEqual(frames[2]["command"], "set_course_override")

    def test_discussion_runner_respects_dynamic_disable_before_publish(self):
        from chaoxing_desktop.discussion import DiscussionRunner

        cfg = to_payload(defaults())
        cfg["discussion"].update(enabled="true", reply_level="fixed_good", auto_submit="true")
        rt = RuntimeConfig(cfg)
        channel = SimpleNamespace(send=Mock(), control=None, run_id="run-1")
        router = AnswerRouter(cfg, channel)
        topic = SimpleNamespace(
            uid="u1", course_id="c1", clazz_id="z1", space_id="s1", topic_id="t1",
            title="主题", body="内容", minimum=0, maximum=100, has_images=False, can_publish=True,
        )
        adapter = Mock()
        adapter.resolve.return_value = topic

        def own_reply_and_disable(_topic):
            # 模拟生成草稿后、发布前动态关闭该课讨论处理开关
            rt.set_course_override("c1", "z1", {"discussion": {"enabled": "false"}})
            return SimpleNamespace(reply_id="", known=True, content="")

        adapter.own_reply.side_effect = own_reply_and_disable
        job = {"required": True, "isPassed": False, "server_finished": False, "mid": "m1"}
        with tempfile.TemporaryDirectory() as tmp:
            runner = DiscussionRunner(cfg, channel, router, adapter, Path(tmp), runtime_config=rt)
            outcome = runner.process({"courseId": "c1", "clazzId": "z1", "title": "课1"}, job, {"cardid": "k1"})
        self.assertEqual(outcome.stage, "draft")
        adapter.publish_once.assert_not_called()


class WorkbenchRuntimeConfigTest(unittest.TestCase):
    def test_backend_hot_edit_and_course_override_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_data = os.environ.get("CHAOXING_DESKTOP_DATA")
            os.environ["CHAOXING_DESKTOP_DATA"] = tmp
            try:
                backend = WorkbenchBackend(lambda _msg: None)
                backend.demo_mode = True
                backend.operation = "run"
                backend.controller.active = True
                backend.controller.stopping = False
                backend.controller.update_config = Mock()
                backend.controller.set_course_override = Mock()
                backend._task_model.reset([
                    dict(id="demo-101:0", title="01 · 视频学习", course="Python · 演示",
                         courseId="demo-101", clazzId="01", pointId="0", status="running"),
                    dict(id="demo-102:0", title="01 · 音频学习", course="大学英语 · 演示",
                         courseId="demo-102", clazzId="02", pointId="0", status="waiting"),
                ])

                # 可热改项在运行中允许修改并同步给 worker
                self.assertTrue(is_hot_editable("common", "speed"))
                self.assertFalse(is_hot_editable("common", "ignore_completion_cache"))
                backend.setValue("common", "speed", "1.75")
                self.assertEqual(backend.config["common"]["speed"], "1.75")
                backend.controller.update_config.assert_called_once()
                pushed = backend.controller.update_config.call_args.args[0]
                self.assertEqual(pushed["common"]["speed"], 1.75)

                # 运行中不可热改项应保持锁定
                backend.setValue("common", "ignore_completion_cache", "true")
                self.assertEqual(backend.config["common"]["ignore_completion_cache"], "false")

                # 单课临时覆盖仅作用于该课，不改全局 config
                result = backend.setCourseOverride("demo-101", "01", {
                    "common": {"speed": "1.25", "jobs": "2"},
                    "tiku": {"submit": "true"},
                })
                self.assertEqual(result, {"ok": True, "count": 3})
                self.assertEqual(backend.config["common"]["speed"], "1.75")
                self.assertEqual(backend.config["tiku"]["submit"], "false")
                backend.controller.set_course_override.assert_called_once()
                cid, clz, typed = backend.controller.set_course_override.call_args.args
                self.assertEqual((cid, clz), ("demo-101", "01"))
                self.assertEqual(typed["common"]["speed"], 1.25)
                self.assertEqual(typed["common"]["jobs"], 2)
                self.assertEqual(typed["tiku"]["submit"], "true")

                rows = {r["courseId"]: r for r in backend.taskCourseRows()}
                self.assertEqual(rows["demo-101"]["overrideCount"], 3)
                self.assertIn("视频倍速：1.25", rows["demo-101"]["overrideSummary"])
                self.assertEqual(rows["demo-102"]["overrideCount"], 0)

                info = backend.getCourseOverride("demo-101", "01")
                self.assertEqual(info["overrides"]["common"]["speed"], "1.25")
                self.assertEqual(info["globalValues"]["common"]["speed"], "1.75")

                # 任务结束后临时覆盖自动清空
                backend.controller.active = False
                backend._run_completed = True
                backend.on_finished(0)
                self.assertEqual(backend._course_overrides, {})
                rows_after = {r["courseId"]: r for r in backend.taskCourseRows()}
                self.assertEqual(rows_after["demo-101"]["overrideCount"], 0)
                with self.assertRaises(ValueError):
                    backend.setCourseOverride("demo-101", "01", {"common": {"speed": "1.5"}})
                # 防止前一个单元测试遗留未关闭的后台资源
                backend.shutdown()
            finally:
                if old_data is None:
                    os.environ.pop("CHAOXING_DESKTOP_DATA", None)
                else:
                    os.environ["CHAOXING_DESKTOP_DATA"] = old_data

    def test_winui_bridge_live_config_and_course_override_over_pipe(self):
        desktop = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data, tempfile.TemporaryFile(mode="w+b") as errors:
            env = dict(os.environ, CHAOXING_DESKTOP_DATA=data, PYTHONUTF8="1")
            proc = subprocess.Popen(
                [sys.executable, "-u", str(desktop / "run.py"), "--bridge"],
                cwd=desktop,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                encoding="utf-8",
            )
            try:
                req_id = 0
                state = {}

                def read_until(predicate, *, check_current=False):
                    messages = []
                    if check_current and predicate(None):
                        return None, messages
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            errors.seek(0)
                            self.fail(errors.read().decode("utf-8", "replace"))
                        msg = json.loads(line)
                        if msg.get("type") == "state" and isinstance(msg.get("data"), dict):
                            state.update(msg["data"])
                        messages.append(msg)
                        if predicate(msg):
                            return msg, messages

                def call(method, *args):
                    nonlocal req_id
                    req_id += 1
                    rid = str(req_id)
                    proc.stdin.write(json.dumps({"id": rid, "method": method, "args": list(args)}) + "\n")
                    proc.stdin.flush()
                    return read_until(lambda m: m is not None and m.get("type") == "response" and m.get("id") == rid)

                ready, _ = read_until(lambda m: m is not None and m.get("type") == "ready")
                self.assertIn("common.speed", ready["data"]["hotEditableFields"])
                self.assertNotIn("common.ignore_completion_cache", ready["data"]["hotEditableFields"])
                self.assertTrue(ready["data"]["courseOverrideSchema"])

                call("loadDemo")
                read_until(
                    lambda _m: state.get("summary", {}).get("busy") is False
                    and len(state.get("courses", [])) == 3,
                    check_current=True,
                )
                call("selectVisible", True)
                call("setValue", "common", "course_jobs", "1")
                call("setValue", "common", "jobs", "1")
                call("startTasks")
                # 等到任务运行并收到 taskCourses
                read_until(
                    lambda _m: state.get("summary", {}).get("runActive") is True
                    and len(state.get("taskCourses", [])) == 3,
                    check_current=True,
                )

                # 运行中修改全局配置（倍速与并发）并保存
                resp, _ = call("setValue", "common", "speed", "2")
                self.assertNotIn("error", resp)
                resp, _ = call("setValue", "common", "course_jobs", "3")
                self.assertNotIn("error", resp)
                save_resp, _ = call("save")
                self.assertIs(save_resp.get("result"), True)

                # 运行中为 demo-101 设置单课临时覆盖
                ov_resp, _ = call("setCourseOverride", "demo-101", "01", {"common": {"speed": "1.2", "jobs": "2"}})
                self.assertEqual(ov_resp.get("result"), {"ok": True, "count": 2})

                get_resp, _ = call("getCourseOverride", "demo-101", "01")
                self.assertEqual(get_resp["result"]["overrides"]["common"]["speed"], "1.2")

                # 确认 settings.ini 保留全局值，不包含单课覆盖
                saved_ini = (Path(data) / "settings.ini").read_text(encoding="utf-8")
                self.assertIn("speed = 2", saved_ini)
                self.assertIn("course_jobs = 3", saved_ini)
                self.assertIn("jobs = 1", saved_ini)
                self.assertNotIn("speed = 1.2", saved_ini)

                # 等待演示任务跑完
                read_until(
                    lambda _m: state.get("summary", {}).get("busy") is False
                    and state.get("summary", {}).get("progress") == 100,
                    check_current=True,
                )

                close_resp, _ = call("close")
                self.assertIs(close_resp.get("result"), True)
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=15), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
                if proc.stdout and not proc.stdout.closed:
                    proc.stdout.close()
