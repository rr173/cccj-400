"""远程双屏课堂录制服务（事件溯源，纯标准库实现）。

核心不变式：
1. 课堂钟只在 running 区间累加；暂停时冻结，恢复后继续推进。
2. 事实（显示片段）以「现场被记录/显示时」的课堂钟、区间与拍号定位，
   而不是以送达服务的时刻定位——迟到材料按其证据插入原位置。
3. 屏幕可独立切换备份设备；每次切换递增 epoch，旧设备被 fencing，
   只能补送切换前已保存的事实，不能再发起新直播。
4. 录制锁定后，原索引不可变；能证明锁定前已播放的迟到材料另出补充记录。
5. 剪辑单是对锁定索引的引用，三方合并不改写原录制；复习版按发布时
   内容固定、领取时按当前权限整份校验。
"""

from .attendance import attendance_seconds, merge_intervals, union_seconds
from .clock import ClassroomClock, Interval
from .content import Content
from .course import MakeupCoordinator
from .gradebook import GradebookCoordinator
from .grading import GradingState, ItemRule, work_projection
from .editing import (
    MergeConflict,
    MergeResult,
    Segment,
    Selection,
    merge_edit_lists,
)
from .events import Event, event_from_dict
from .makeup import CourseState, SessionSpec
from .service import ClassroomService, ServiceError
from .index import build_recording_index, index_digest
from .playback import render_transcript, segment_role
from .storage import EventStore

__all__ = [
    "ClassroomClock",
    "Interval",
    "Content",
    "Event",
    "event_from_dict",
    "MergeConflict",
    "MergeResult",
    "Segment",
    "Selection",
    "merge_edit_lists",
    "ClassroomService",
    "ServiceError",
    "MakeupCoordinator",
    "GradebookCoordinator",
    "GradingState",
    "ItemRule",
    "work_projection",
    "CourseState",
    "SessionSpec",
    "attendance_seconds",
    "merge_intervals",
    "union_seconds",
    "index_digest",
    "build_recording_index",
    "render_transcript",
    "segment_role",
    "EventStore",
]
