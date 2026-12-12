"""v2.66.0: `task_executor_parts` 拆分职责子包（全文件 <800L、全函数 <=180L）。"""

from __future__ import annotations

from app.extensions.runtime.task_executor_parts.drama_links_runner import SHARE_LINK_STAGES, TaskDramaLinksMixin
from app.extensions.runtime.task_executor_parts.history_and_state import (
    ExecutionPayload,
    TaskStateHelpersMixin,
    _merge_transferred_history,
    _normalize_transferred_history,
    _plugin_meta_value,
    _safe_json_list,
    _truncate,
)
from app.extensions.runtime.task_executor_parts.task_body_finalize import TaskBodyFinalizeMixin
from app.extensions.runtime.task_executor_parts.task_body_prep import TaskBodyPrepMixin
from app.extensions.runtime.task_executor_parts.task_body_runner import TaskBodyRunnerMixin

__all__ = [
    "ExecutionPayload",
    "SHARE_LINK_STAGES",
    "TaskBodyFinalizeMixin",
    "TaskBodyPrepMixin",
    "TaskBodyRunnerMixin",
    "TaskDramaLinksMixin",
    "TaskStateHelpersMixin",
    "_merge_transferred_history",
    "_normalize_transferred_history",
    "_plugin_meta_value",
    "_safe_json_list",
    "_truncate",
]
