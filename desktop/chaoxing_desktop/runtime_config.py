"""任务运行中热更新配置与单课临时覆盖的统一契约与线程安全状态。"""
from __future__ import annotations

import copy
import threading

from .config import (
    ACTIVITY_CHOICES,
    ACTIVITY_TEXTS,
    BANK_REVIEW_POLICIES,
    BOOLEAN_KEYS,
    DISCUSSION_LEVELS,
    MAX_CHAPTERS,
    MAX_COURSES,
    parse_text,
    serialize,
    to_payload,
    validate,
)
from .settings_schema import SCHEMA, field, group

# 运行中允许在设置页直接修改并热同步到当前任务的字段。
# 账号会话、登录方式、日志目录及开跑前生效的「忽略完成缓存」继续保持运行中锁定。
HOT_EDITABLE_FIELDS: frozenset[tuple[str, str]] = frozenset({
    # common
    ("common", "course_jobs"),
    ("common", "jobs"),
    ("common", "notopen_action"),
    ("common", "retry_interval"),
    ("common", "speed"),
    ("common", "work_redo_enabled"),
    ("common", "work_max_retries"),
    ("common", "add_learning_count"),
    ("common", "target_count"),
    # tiku
    ("tiku", "submit"),
    ("tiku", "delay"),
    ("tiku", "true_list"),
    ("tiku", "false_list"),
    # desktop
    ("desktop", "manual_fallback"),
    ("desktop", "random_fallback"),
    ("desktop", "auto_save"),
    ("desktop", "auto_login"),
    # matching
    ("matching", "bank_review_policy"),
    ("matching", "fuzzy_options"),
    ("matching", "min_similarity"),
    ("matching", "min_margin"),
    ("matching", "reuse_similar"),
    ("matching", "title_similarity"),
    # ai
    ("ai", "enabled"),
    ("ai", "provider"),
    ("ai", "endpoint"),
    ("ai", "key"),
    ("ai", "model"),
    ("ai", "vision"),
    ("ai", "image_confirm_policy"),
    ("ai", "min_interval_seconds"),
    ("ai", "http_proxy"),
    ("ai", "check_connection"),
    ("ai", "timeout"),
    ("ai", "retries"),
    ("ai", "request_limit"),
    ("ai", "token_warning"),
    # question_bank
    ("question_bank", "providers"),
    ("question_bank", "yanxi_tokens"),
    ("question_bank", "yanxi_endpoint"),
    ("question_bank", "yanxi_timeout"),
    ("question_bank", "yanxi_min_interval"),
    ("question_bank", "yanxi_retries"),
    ("question_bank", "yanxi_query_variants"),
    ("question_bank", "yanxi_variant_limit"),
    ("question_bank", "go_authorization"),
    ("question_bank", "go_endpoint"),
    ("question_bank", "go_timeout"),
    ("question_bank", "go_min_interval"),
    ("question_bank", "go_retry_times"),
    ("question_bank", "go_retry_backoff"),
    ("question_bank", "like_tokens"),
    ("question_bank", "like_endpoint"),
    ("question_bank", "like_timeout"),
    ("question_bank", "like_min_interval"),
    ("question_bank", "likeapi_search"),
    ("question_bank", "likeapi_vision"),
    ("question_bank", "likeapi_model"),
    ("question_bank", "likeapi_retry"),
    ("question_bank", "likeapi_retry_times"),
    ("question_bank", "adapter_url"),
    ("question_bank", "adapter_timeout"),
    ("question_bank", "adapter_min_interval"),
    ("question_bank", "adapter_retries"),
    ("question_bank", "declarative_definition"),
    ("question_bank", "declarative_token"),
    ("question_bank", "declarative_timeout"),
    ("question_bank", "declarative_min_interval"),
    ("question_bank", "declarative_retries"),
    ("question_bank", "request_budget"),
    # discussion
    ("discussion", "enabled"),
    ("discussion", "reply_level"),
    ("discussion", "auto_submit"),
    # activity
    ("activity", "enabled"),
    ("activity", "choice_strategy"),
    ("activity", "text_strategy"),
    ("activity", "reply_level"),
    ("activity", "auto_submit"),
    # notification
    ("notification", "provider"),
    ("notification", "url"),
    ("notification", "tg_chat_id"),
})

# 会向平台提交或发布数据的写入开关，运行中或单课临时开启时须显式确认。
WRITE_POLICY_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("tiku", "submit", "测验自动提交"),
    ("discussion", "auto_submit", "讨论自动发布"),
    ("activity", "auto_submit", "投票／问卷自动提交"),
)

COURSE_OVERRIDE_SCHEMA = [
    group("学习与调度", "仅影响本次运行中的该课程；留空或选择「跟随全局」时按全局设置执行。", [
        field("视频倍速", "common", "speed", "number", 1, 2),
        field("本课同时处理的章节数", "common", "jobs", "integer", 1, MAX_CHAPTERS),
        field("未开放章节", "common", "notopen_action", "choice", choices=[
            ("重试（最多 5 轮）", "retry"),
            ("询问后跳过或停止", "ask"),
            ("直接跳过", "continue"),
        ]),
        field("重试间隔 / 秒", "common", "retry_interval", "number", .1, 3600,
              depends=dict(section="common", key="notopen_action", value="retry", reason="选择重试未开放章节后生效")),
        field("答错后允许重做", "common", "work_redo_enabled", "bool"),
        field("最多重做次数", "common", "work_max_retries", "integer", 0, 20,
              depends=dict(section="common", key="work_redo_enabled", value="true", reason="开启答错后允许重做后生效")),
        field("任务结束后追加学习次数", "common", "add_learning_count", "bool"),
        field("目标总次数", "common", "target_count", "integer", 1, 100000,
              depends=dict(section="common", key="add_learning_count", value="true", reason="开启追加学习次数后生效")),
    ]),
    group("测验与答题策略", "", [
        field("全部题目填完后自动提交", "tiku", "submit", "bool"),
        field("人工补全", "desktop", "manual_fallback", "bool"),
        field("随机补全", "desktop", "random_fallback", "bool"),
        field("题库答案审核", "matching", "bank_review_policy", "choice", choices=BANK_REVIEW_POLICIES),
    ]),
    group("AI 策略", "开启 AI 补全时需先在全局「题库与 AI」配置好服务地址、API Key 和模型。", [
        field("启用 AI 补全", "ai", "enabled", "bool"),
        field("启用 AI 图片识别", "ai", "vision", "bool",
              depends=dict(section="ai", key="enabled", value="true", reason="启用 AI 补全后生效")),
        field("AI 发图确认策略", "ai", "image_confirm_policy", "choice", choices=[
            ("每次弹窗确认（默认）", "ask"),
            ("始终允许发送给 AI", "always_allow"),
            ("始终跳过图片题", "always_skip"),
        ], depends=dict(section="ai", key="vision", value="true", reason="开启 AI 图片识别后生效")),
    ]),
    group("讨论与投票／问卷", "", [
        field("启用讨论任务处理", "discussion", "enabled", "bool"),
        field("讨论回复水平", "discussion", "reply_level", "choice", choices=DISCUSSION_LEVELS,
              depends=dict(section="discussion", key="enabled", value="true", reason="启用讨论任务处理后生效")),
        field("生成后自动提交讨论回复", "discussion", "auto_submit", "bool",
              depends=dict(section="discussion", key="enabled", value="true", reason="启用讨论任务处理后生效")),
        field("启用投票／问卷处理", "activity", "enabled", "bool"),
        field("选择题策略", "activity", "choice_strategy", "choice", choices=ACTIVITY_CHOICES,
              depends=dict(section="activity", key="enabled", value="true", reason="启用投票／问卷处理后生效")),
        field("文本题策略", "activity", "text_strategy", "choice", choices=ACTIVITY_TEXTS,
              depends=dict(section="activity", key="enabled", value="true", reason="启用投票／问卷处理后生效")),
        field("活动 AI 回复水平", "activity", "reply_level", "choice", choices=DISCUSSION_LEVELS[:3],
              depends=dict(section="activity", key="enabled", value="true", reason="启用投票／问卷处理后生效")),
        field("生成后自动提交投票／问卷", "activity", "auto_submit", "bool",
              depends=dict(section="activity", key="enabled", value="true", reason="启用投票／问卷处理后生效")),
    ]),
]

COURSE_OVERRIDE_SPECS: dict[tuple[str, str], dict] = {
    (spec["section"], spec["key"]): spec
    for grp in COURSE_OVERRIDE_SCHEMA
    for spec in grp["fields"]
}
COURSE_OVERRIDE_FIELDS: frozenset[tuple[str, str]] = frozenset(COURSE_OVERRIDE_SPECS)

_FIELD_TITLES: dict[tuple[str, str], str] = {
    (spec["section"], spec["key"]): spec["title"]
    for groups in SCHEMA.values()
    for grp in groups
    for spec in grp["fields"]
}
for _pair, _spec in COURSE_OVERRIDE_SPECS.items():
    _FIELD_TITLES.setdefault(_pair, _spec["title"])


def is_hot_editable(section: str, key: str) -> bool:
    return (section, key) in HOT_EDITABLE_FIELDS


def hot_editable_field_ids() -> list[str]:
    return sorted(f"{section}.{key}" for section, key in HOT_EDITABLE_FIELDS)


def field_title(section: str, key: str) -> str:
    return _FIELD_TITLES.get((section, key), f"{section}.{key}")


def normalize_course_overrides(base_config, raw_overrides, *, check_services: bool = False):
    """校验单课临时覆盖并同时返回字符串形式与 worker 使用的类型化负载。"""
    if raw_overrides is None:
        return {}, {}
    if not isinstance(raw_overrides, dict):
        raise ValueError("单课临时配置格式无效。")
    cleaned: dict[str, dict[str, str]] = {}
    for section, items in raw_overrides.items():
        if not isinstance(section, str) or not isinstance(items, dict):
            raise ValueError("单课临时配置分区无效。")
        for key, value in items.items():
            if not isinstance(key, str) or (section, key) not in COURSE_OVERRIDE_FIELDS:
                raise ValueError(f"不支持单课临时覆盖该配置项：{section}.{key}")
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                continue
            spec = COURSE_OVERRIDE_SPECS[(section, key)]
            if spec["kind"] == "bool":
                text = text.lower()
            cleaned.setdefault(section, {})[key] = text

    candidate = parse_text(serialize(base_config))
    for section, items in cleaned.items():
        for key, value in items.items():
            candidate[section][key] = value
    validate(candidate, services=check_services)
    typed_full = to_payload(candidate)
    typed_overrides = {
        section: {key: typed_full[section][key] for key in items}
        for section, items in cleaned.items()
    }
    return cleaned, typed_overrides


def count_overrides(overrides: dict | None) -> int:
    if not isinstance(overrides, dict):
        return 0
    return sum(len(items) for items in overrides.values() if isinstance(items, dict))


def format_override_summary(overrides: dict | None) -> str:
    if not isinstance(overrides, dict):
        return ""
    parts = []
    for section, items in overrides.items():
        if not isinstance(items, dict):
            continue
        for key, value in items.items():
            spec = COURSE_OVERRIDE_SPECS.get((section, key))
            if spec is None:
                continue
            label = value
            if spec["kind"] == "bool":
                label = "启用" if str(value).lower() == "true" else "关闭"
            elif spec["kind"] == "choice":
                label = next((c["label"] for c in spec["choices"] if c["value"] == value), value)
            parts.append(f"{spec['title']}：{label}")
    return "；".join(parts)


def coerce_typed_overrides(raw: dict | None) -> dict[str, dict]:
    """在 worker 边界校验并转换单课临时覆盖的类型化字段。"""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("单课覆盖数据无效")
    result: dict[str, dict] = {}
    for section, items in raw.items():
        if not isinstance(section, str) or not isinstance(items, dict):
            continue
        for key, value in items.items():
            if (section, key) not in COURSE_OVERRIDE_FIELDS:
                continue
            spec = COURSE_OVERRIDE_SPECS[(section, key)]
            if section == "common":
                if spec["kind"] == "bool":
                    coerced = value if isinstance(value, bool) else str(value).lower() == "true"
                elif spec["kind"] == "integer":
                    coerced = int(value)
                elif spec["kind"] == "number":
                    coerced = float(value)
                else:
                    coerced = str(value)
            elif section in BOOLEAN_KEYS and key in BOOLEAN_KEYS[section]:
                coerced = "true" if (value is True or str(value).lower() == "true") else "false"
            else:
                coerced = str(value)
            result.setdefault(section, {})[key] = coerced
    return result


class RuntimeConfig:
    """Worker 内部使用的线程安全动态配置容器（单课临时覆盖优先于全局配置）。"""

    def __init__(self, initial_payload: dict):
        self._lock = threading.RLock()
        self._global = copy.deepcopy(initial_payload)
        self._overrides: dict[tuple[str, str], dict[str, dict]] = {}
        self._version = 0
        self._listeners = []

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def add_listener(self, callback) -> None:
        with self._lock:
            self._listeners.append(callback)

    def _notify(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback()
            except Exception:
                pass

    def update_global(self, payload: dict) -> list[str]:
        """更新全局运行配置，返回发生变化的字段名列表。"""
        if not isinstance(payload, dict) or "common" not in payload:
            return []
        changed = []
        with self._lock:
            old = self._global
            new = copy.deepcopy(payload)
            # 保留只读的登录凭据与开跑前缓存开关，避免运行中意外覆盖会话信息。
            for locked in ("username", "password", "use_cookies", "ignore_completion_cache"):
                if locked in old.get("common", {}):
                    new["common"][locked] = old["common"][locked]
            for section, items in new.items():
                if not isinstance(items, dict):
                    continue
                old_items = old.get(section, {})
                for key, value in items.items():
                    if is_hot_editable(section, key) and old_items.get(key) != value:
                        changed.append(field_title(section, key))
            self._global = new
            self._version += 1
        self._notify()
        return changed

    def set_course_override(self, course_id: str, clazz_id: str, overrides: dict | None) -> int:
        key = (str(course_id), str(clazz_id))
        coerced = coerce_typed_overrides(overrides)
        with self._lock:
            if coerced:
                self._overrides[key] = coerced
            else:
                self._overrides.pop(key, None)
            self._version += 1
        self._notify()
        return count_overrides(coerced)

    def effective_global(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._global)

    def effective_for(self, key: tuple[str, str] | None = None) -> dict:
        with self._lock:
            merged = copy.deepcopy(self._global)
            override = self._overrides.get((str(key[0]), str(key[1]))) if key else None
            if override:
                for section, items in override.items():
                    merged.setdefault(section, {}).update(items)
            return merged

    def common_for(self, key: tuple[str, str] | None = None) -> dict:
        return self.effective_for(key)["common"]

    def speed_for(self, key: tuple[str, str] | None = None) -> float:
        with self._lock:
            base = float(self._global["common"].get("speed", 1.0))
            if key:
                override = self._overrides.get((str(key[0]), str(key[1])), {}).get("common", {})
                if "speed" in override:
                    base = float(override["speed"])
            return max(1.0, min(2.0, base))

    def jobs_for(self, key: tuple[str, str] | None = None) -> int:
        with self._lock:
            base = int(self._global["common"].get("jobs", 1))
            if key:
                override = self._overrides.get((str(key[0]), str(key[1])), {}).get("common", {})
                if "jobs" in override:
                    base = int(override["jobs"])
            return max(1, min(MAX_CHAPTERS, base))

    def course_jobs(self) -> int:
        with self._lock:
            base = int(self._global["common"].get("course_jobs", 1))
            return max(1, min(MAX_COURSES, base))
