"""课堂服务：命令处理 + 事件重放 + 证据校验 + 锁定/补充记录。

所有状态迁移都先落事件日志再更新内存，重启后从日志完整重建，
因此索引永远不会「以当前设备和最新时钟重新解释」较早的事实——
事实的位置在它被接受时就由证据固定下来。
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import threading
from dataclasses import dataclass
from typing import Iterable

from .clock import ClassroomClock, Interval
from .content import Content
from .editing import (
    Segment,
    Selection,
    merge_edit_lists,
    segment_from_any,
    segments_to_dicts,
)
from .events import (
    ClassStarted,
    ClockPaused,
    ClockResumed,
    DeviceSwitched,
    DisplayFact,
    EditListCommitted,
    Event,
    Proof,
    RecordAccessSet,
    RecordingLocked,
    ReviewPublished,
)
from .index import build_recording_index, canonical_json, index_digest, proof_digest
from .storage import EventStore


class ServiceError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details or dict(details or {})


# 拒绝原因码（同时写入审计日志）
ERR_NOT_STARTED = "CLASS_NOT_STARTED"
ERR_ALREADY_STARTED = "CLASS_ALREADY_STARTED"
ERR_UNKNOWN_SCREEN = "UNKNOWN_SCREEN"
ERR_CLOCK_STATE = "CLOCK_STATE_CONFLICT"
ERR_LOCKED = "RECORDING_LOCKED"
ERR_UNAUTHORIZED = "UNAUTHORIZED_CONTROLLER"
ERR_DEVICE_FENCED = "DEVICE_FENCED"
ERR_PROOF_DIGEST = "PROOF_DIGEST_MISMATCH"
ERR_PROOF_LOCATION = "PROOF_LOCATION_INVALID"
ERR_PROOF_EPOCH = "PROOF_EPOCH_NOT_ACTIVE"
ERR_PROOF_DUPLICATE = "PROOF_DUPLICATE"
ERR_PROOF_ORDER = "PROOF_ORDER_CONFLICT"
ERR_PROOF_SAVE_SEQ = "PROOF_SAVE_SEQ_REUSED"
ERR_LIVE_CLOCK = "LIVE_CLOCK_MISMATCH"
ERR_LIVE_BEAT = "LIVE_BEAT_NOT_NEXT"
ERR_LIVE_WHILE_PAUSED = "LIVE_REJECTED_WHILE_PAUSED"
ERR_AFTER_LOCK_WINDOW = "PROOF_AFTER_LOCK_WINDOW"

# 复习剪辑单 / 发布 / 权限
ERR_EDIT_NOT_LOCKED = "EDIT_REQUIRES_LOCKED_RECORDING"
ERR_EDIT_BASE_UNKNOWN = "EDIT_BASE_VERSION_UNKNOWN"
ERR_EDIT_CONFLICT = "EDIT_MERGE_CONFLICT"
ERR_SEGMENT_ID_INVALID = "SEGMENT_ID_INVALID"
ERR_SEGMENT_SELECTION = "SEGMENT_SELECTION_INVALID"
ERR_PUBLISH_EMPTY = "PUBLISH_EMPTY_EDIT_LIST"
ERR_PUBLISH_UNAVAILABLE = "PUBLISH_ENTRY_UNAVAILABLE"
ERR_PUBLISH_UNKNOWN = "PUBLISH_ID_UNKNOWN"
ERR_REVIEW_RETRACTED = "REVIEW_PUBLICATION_RETRACTED"


@dataclass
class Assignment:
    device_id: str
    epoch: int
    wall_from: int          # 该代次生效的墙上时间
    clock_at_switch: int


def _serialized(method):
    """进程内串行化状态读写：每次编辑/发布/领取看到一次完整的状态。"""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class ClassroomService:
    def __init__(self, store: EventStore, data_dir: str | None = None):
        self.store = store
        self.data_dir = data_dir or os.path.dirname(os.path.abspath(store.path))
        self._lock = threading.RLock()
        self._events: list[Event] = []
        self._clock: ClassroomClock | None = None
        self._classroom_id: str | None = None
        self._controllers: set[str] = set()
        # screen_id -> Assignment 栈（当前在末尾）
        self._assignments: dict[str, list[Assignment]] = {}
        # (screen_id, interval_seq) -> {beat: DisplayFact}
        self._facts: dict[tuple[str, int], dict[int, DisplayFact]] = {}
        self._digests: set[str] = set()
        # device_id -> 已接受事实使用过的 save_seq 集合
        self._device_save_seq: dict[str, set[int]] = {}
        self._live_view: dict[str, dict] = {}
        self._locked = False
        self._lock_wall: int | None = None
        self._lock_clock: int | None = None
        self._lock_digest: str | None = None
        self._supplement_counter = 0
        # ---- 复习剪辑单 -------------------------------------------------
        # 已提交的剪辑单版本，按提交顺序
        self._edit_versions: list[dict] = []
        # edit_id -> 该版本的完整片段列表（tuple[Segment]）
        self._edit_snapshots: dict[str, tuple[Segment, ...]] = {}
        # ---- 班级可见 ---------------------------------------------------
        # (screen_id, interval_seq, beat) -> (classroom_ids, granted)
        self._record_access: dict[tuple[str, int, int], tuple[frozenset[str], bool]] = {}
        # ---- 复习版发布 -------------------------------------------------
        self._publications: list[dict] = []
        self._publish_by_class: dict[tuple[str, int], dict] = {}
        self._reload()

    # ------------------------------------------------------------------
    # 重放与恢复
    # ------------------------------------------------------------------

    def _reload(self) -> None:
        if not os.path.exists(self.store.path):
            # 课堂可以晚于课程创建（例如补课场次的课堂服务由协调器开场时建立）；
            # 空日志是合法的「尚未开始」状态，CRLF/缺失文件都不应报错。
            self._supplement_counter = len(self._list_supplement_files())
            return
        for event in self.store.load():
            self._apply(event)
        if self._locked:
            index = build_recording_index(self._events)
            digest = index_digest(index)
            if digest != self._lock_digest:
                raise ServiceError(
                    "INDEX_TAMPERED",
                    "重放得到的索引摘要与锁定摘要不一致",
                    {"expected": self._lock_digest, "actual": digest},
                )
            self._write_index_artifacts(index, digest)
        self._supplement_counter = len(self._list_supplement_files())

    def _apply(self, event: Event) -> None:
        """纯状态迁移：不校验、不报错（日志即权威）。"""
        self._events.append(event)
        name = type(event).__name__
        if name == "ClassStarted":
            self._classroom_id = event.classroom_id
            self._controllers = set(event.screens.get("_controllers", ["director"]))
            # 重放时时钟可能已由先前重放建立，不能覆盖
            if self._clock is None:
                self._clock = ClassroomClock(event.wall_at)
            for screen_id, spec in event.screens.items():
                if screen_id == "_controllers":
                    continue
                self._assignments[screen_id] = [
                    Assignment(
                        device_id=spec["device_id"],
                        epoch=spec["epoch"],
                        wall_from=event.wall_at,
                        clock_at_switch=0,
                    )
                ]
                self._live_view[screen_id] = {
                    "device_id": spec["device_id"],
                    "epoch": spec["epoch"],
                    "current_content": None,
                    "last_beat": 0,
                    "last_event_id": None,
                }
        elif name == "ClockPaused":
            self._clock.pause(event.wall_at)
        elif name == "ClockResumed":
            self._clock.resume(event.wall_at)
        elif name == "DeviceSwitched":
            stack = self._assignments[event.screen_id]
            stack.append(
                Assignment(
                    device_id=event.new_device_id,
                    epoch=event.new_epoch,
                    wall_from=event.wall_at,
                    clock_at_switch=event.clock,
                )
            )
            view = self._live_view[event.screen_id]
            view["device_id"] = event.new_device_id
            view["epoch"] = event.new_epoch
        elif name == "DisplayFact":
            key = (event.screen_id, event.proof.interval_seq)
            self._facts.setdefault(key, {})[event.proof.beat] = event
            self._digests.add(event.proof.digest)
            self._device_save_seq.setdefault(
                event.proof.device_id, set()
            ).add(event.proof.save_seq)
            if not event.post_lock:
                view = self._live_view[event.screen_id]
                # 只有同步直播（保存即送达）刷新当前画面；
                # 迟到补录哪怕落在仍开放的区间，也不得改写当前画面。
                is_synchronous_live = (
                    event.proof.wall_saved_at == event.delivered_wall_at
                    and not event.late
                )
                if is_synchronous_live:
                    view["current_content"] = event.content.to_dict()
                    view["last_beat"] = event.proof.beat
                    view["last_event_id"] = event.event_id
        elif name == "RecordingLocked":
            self._locked = True
            self._lock_wall = event.wall_at
            self._lock_clock = event.clock
            self._lock_digest = event.index_digest
        elif name == "EditListCommitted":
            snapshot = tuple(segment_from_any(s) for s in event.segments)
            self._edit_versions.append(
                {
                    "version": event.version,
                    "edit_id": event.edit_id,
                    "editor_id": event.editor_id,
                    "base_edit_id": event.base_edit_id,
                    "merged": event.merged,
                    "segments": segments_to_dicts(snapshot),
                }
            )
            self._edit_snapshots[event.edit_id] = snapshot
        elif name == "RecordAccessSet":
            key = (event.screen_id, event.interval_seq, event.beat)
            if event.granted:
                self._record_access[key] = (
                    frozenset(event.classroom_ids),
                    True,
                )
            else:
                self._record_access.pop(key, None)
        elif name == "ReviewPublished":
            snapshot = tuple(segment_from_any(s) for s in event.segments)
            record = {
                "publish_id": event.publish_id,
                "classroom_id": event.classroom_id,
                "edit_id": event.edit_id,
                "segments": segments_to_dicts(snapshot),
            }
            self._publications.append(record)
            self._publish_by_class[(event.classroom_id, event.publish_id)] = record

    # ------------------------------------------------------------------
    # 小工具
    # ------------------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._clock is not None

    @property
    def locked(self) -> bool:
        return self._locked

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    @property
    def classroom_id(self) -> str | None:
        return self._classroom_id

    @property
    def start_wall(self) -> int | None:
        first = next(
            (e for e in self._events if type(e).__name__ == "ClassStarted"),
            None,
        )
        return first.wall_at if first else None

    @property
    def lock_wall(self) -> int | None:
        return self._lock_wall

    @property
    def lock_clock(self) -> int | None:
        return self._lock_clock

    def running_spans(self, wall_until: int | None = None) -> list[tuple[int, int]]:
        """课堂钟处于 running 状态的墙钟区间（左闭右开）。

        最后一个开放区间的终点取「锁定墙上时间」或调用方给的当前时间；
        暂停期不在其中，因此补课出勤不会把暂停秒数算入。
        """
        if self._clock is None:
            return []
        end_cap = self._lock_wall if self._locked else wall_until
        spans: list[tuple[int, int]] = []
        for interval in self._clock.intervals:
            start = interval.wall_start
            end = interval.wall_end
            if end is None:
                end = end_cap
            if end is None:
                continue
            if end > start:
                spans.append((start, end))
        return spans


    def _require_started(self) -> None:
        if self._clock is None:
            raise ServiceError(ERR_NOT_STARTED, "课堂尚未开始")

    def _require_unlocked(self) -> None:
        if self._locked:
            raise ServiceError(ERR_LOCKED, "录制已锁定，该命令不再接受")

    def _require_controller(self, controller_id: str) -> None:
        if controller_id not in self._controllers:
            raise ServiceError(
                ERR_UNAUTHORIZED,
                f"控制方 {controller_id} 无权执行该操作",
            )

    def _next_event_id(self) -> int:
        return len(self._events) + 1

    def _current(self, screen_id: str) -> Assignment:
        if screen_id not in self._assignments:
            raise ServiceError(ERR_UNKNOWN_SCREEN, f"未知屏幕 {screen_id}")
        return self._assignments[screen_id][-1]

    # ------------------------------------------------------------------
    # 录制记录定位（剪辑单与权限都只按选中的原记录判断）
    # ------------------------------------------------------------------

    def _locked_facts(self) -> list[DisplayFact]:
        """锁定前成立的事实（原索引的全部内容）。"""
        return [
            e for e in self._events if isinstance(e, DisplayFact) and not e.post_lock
        ]

    def _screen_facts(self, screen_id: str, interval_seq: int) -> list[DisplayFact]:
        """某屏幕某区间内锁定前成立的记录（按拍号）。"""
        return [
            f
            for f in self._locked_facts()
            if f.screen_id == screen_id and f.proof.interval_seq == interval_seq
        ]

    def _has_locked_record(
        self, screen_id: str, interval_seq: int, beat: int
    ) -> bool:
        return any(
            f.proof.beat == beat
            for f in self._screen_facts(screen_id, interval_seq)
        )

    def _validate_selection(self, selection: Selection) -> None:
        """选段必须左闭右开、至少命中原索引中的一条锁定前记录。"""
        if selection.interval_seq < 1:
            raise ServiceError(
                ERR_SEGMENT_SELECTION,
                "区间序号必须从 1 开始",
                selection.to_dict(),
            )
        if selection.beat_start <= 0 or selection.beat_end <= selection.beat_start:
            raise ServiceError(
                ERR_SEGMENT_SELECTION,
                "拍号区间必须左闭右开且长度为正",
                selection.to_dict(),
            )
        if selection.screen_id not in self._assignments:
            raise ServiceError(
                ERR_UNKNOWN_SCREEN,
                f"选段引用了未知屏幕 {selection.screen_id}",
                selection.to_dict(),
            )
        facts = self._screen_facts(selection.screen_id, selection.interval_seq)
        if not facts:
            raise ServiceError(
                ERR_SEGMENT_SELECTION,
                "选段引用的屏幕/区间在锁定索引中没有任何记录",
                selection.to_dict(),
            )
        if not any(
            f.proof.beat >= selection.beat_start
            and f.proof.beat < selection.beat_end
            for f in facts
        ):
            raise ServiceError(
                ERR_SEGMENT_SELECTION,
                "选段没有命中任何原记录（终点不包含）",
                selection.to_dict(),
            )

    def _check_segments(self, segments: list[Segment]) -> None:
        """校验片段编号唯一/合法，并校验每条选段都命中锁定索引。"""
        seen_ids: set[int] = set()
        for segment in segments:
            if segment.segment_id <= 0:
                raise ServiceError(
                    ERR_SEGMENT_ID_INVALID,
                    "片段编号必须是正整数",
                    {"segment_id": segment.segment_id},
                )
            if segment.segment_id in seen_ids:
                raise ServiceError(
                    ERR_SEGMENT_ID_INVALID,
                    "同一份剪辑单内片段编号重复",
                    {"segment_id": segment.segment_id},
                )
            seen_ids.add(segment.segment_id)
            self._validate_selection(segment.selection)

    def _history_ids(self) -> set[int]:
        return {
            segment.segment_id
            for snapshot in self._edit_snapshots.values()
            for segment in snapshot
        }

    def _current_edit(self) -> dict | None:
        return self._edit_versions[-1] if self._edit_versions else None

    def _current_segments(self) -> tuple[Segment, ...]:
        current = self._current_edit()
        if current is None:
            return ()
        return self._edit_snapshots[current["edit_id"]]

    def _edit_id_of(self, segments: tuple[Segment, ...]) -> str:
        payload = canonical_json(
            {"schema": "classroom-review-edit/1", "segments": segments_to_dicts(segments)}
        )
        return "edit-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _make_edit_event(
        self,
        *,
        wall_now: int,
        editor_id: str,
        base_edit_id: str | None,
        segments: tuple[Segment, ...],
        merged: bool,
    ) -> EditListCommitted:
        return EditListCommitted(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            version=len(self._edit_versions) + 1,
            edit_id=self._edit_id_of(segments),
            editor_id=editor_id,
            base_edit_id=base_edit_id,
            segments=tuple(segments_to_dicts(segments)),
            merged=merged,
        )

    def _allocations(self) -> dict[int, set[Selection]]:
        """本课堂每个片段编号曾被分配给哪些选段（含本课堂全部历史版本）。"""
        table: dict[int, set[Selection]] = {}
        for snapshot in self._edit_snapshots.values():
            for segment in snapshot:
                table.setdefault(segment.segment_id, set()).add(segment.selection)
        return table

    def _validate_id_allocations(
        self, segments: tuple[Segment, ...], base_ids: set[int]
    ) -> None:
        """新片段编号不得被重新分配给另一次选用。

        出发版本中已存在的编号允许改选段（编辑既有片段）；出发版本中不存在
        但本课堂历史用过的编号，只有恢复同一次选用才允许。
        """
        allocations = self._allocations()
        for segment in segments:
            sid = segment.segment_id
            if sid in base_ids or sid not in allocations:
                continue
            if segment.selection not in allocations[sid]:
                raise ServiceError(
                    ERR_SEGMENT_ID_INVALID,
                    "新增片段的编号已被本课堂的另一选用占用",
                    {
                        "segment_id": sid,
                        "selection": segment.selection.to_dict(),
                        "historical": [
                            sel.to_dict() for sel in sorted(allocations[sid])
                        ],
                    },
                )

    # ------------------------------------------------------------------
    # 复习剪辑单：提交（可落后于出发版本）
    # ------------------------------------------------------------------
    #
    # 片段编号的分配规则：一个编号一旦在本课堂的任一版本中绑定过某个选段，
    # 就不能再作为「另一次选用」绑定别的选段。出发版本里已有的编号视为对
    # 既有片段的编辑（允许改选段）；出发版本里没有的编号若与历史用途不符，
    # 视为把旧编号重新分配给了另一次选用，直接拒绝。
    #

    def commit_edit_list(
        self,
        editor_id: str,
        base_edit_id: str | None,
        segments: list,
        *,
        wall_now: int = 0,
    ) -> dict:
        """提交一份剪辑单，返回提交结果（含合并后当前版本）。"""
        with self._lock:
            self._require_started()
            if not self._locked:
                err = ServiceError(
                    ERR_EDIT_NOT_LOCKED,
                    "剪辑单只能在录制锁定后编辑",
                )
                self._reject(wall_now, "commit_edit_list", err)
                raise err

            submitted = [segment_from_any(s) for s in segments]
            try:
                self._check_segments(submitted)
            except ServiceError as err:
                self._reject(wall_now, "commit_edit_list", err)
                raise

            current = self._current_edit()
            current_segments = self._current_segments()

            if current is None:
                if base_edit_id is not None:
                    err = ServiceError(
                        ERR_EDIT_BASE_UNKNOWN,
                        "出发版本不存在（尚无任何剪辑单版本）",
                        {"base_edit_id": base_edit_id},
                    )
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err
                merged_segments = tuple(submitted)
                merged = False
                try:
                    self._validate_id_allocations(merged_segments, set())
                except ServiceError as err:
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err
            else:
                if base_edit_id is None:
                    err = ServiceError(
                        ERR_EDIT_BASE_UNKNOWN,
                        "首次提交之后必须提供出发版本",
                        {"current_edit_id": current["edit_id"]},
                    )
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err
                if base_edit_id not in self._edit_snapshots:
                    err = ServiceError(
                        ERR_EDIT_BASE_UNKNOWN,
                        "出发版本不是本课堂已提交过的剪辑单版本",
                        {"base_edit_id": base_edit_id},
                    )
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err

                base_segments = self._edit_snapshots[base_edit_id]
                base_ids = {s.segment_id for s in base_segments}
                try:
                    self._validate_id_allocations(tuple(submitted), base_ids)
                except ServiceError as err:
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err

                result = merge_edit_lists(
                    base_segments,
                    current_segments,
                    submitted,
                )
                if not result.ok:
                    err = ServiceError(
                        ERR_EDIT_CONFLICT,
                        "剪辑单合并冲突，当前剪辑单保持原样",
                        {
                            "current_edit_id": current["edit_id"],
                            "conflicts": [c.to_dict() for c in result.conflicts],
                        },
                    )
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err
                merged_segments = result.segments
                merged = base_edit_id != current["edit_id"]
                # 合并可能引入另一方的片段，同样要守住编号分配不变。
                try:
                    self._check_segments(list(merged_segments))
                    self._validate_id_allocations(merged_segments, base_ids)
                except ServiceError as err:
                    self._reject(wall_now, "commit_edit_list", err)
                    raise err

            event = self._make_edit_event(
                wall_now=wall_now,
                editor_id=editor_id,
                base_edit_id=base_edit_id,
                segments=merged_segments,
                merged=merged,
            )
            self._record(event)
            return self._edit_result(event, merged)

    def _edit_result(self, event: EditListCommitted, merged: bool) -> dict:
        return {
            "version": event.version,
            "edit_id": event.edit_id,
            "editor_id": event.editor_id,
            "base_edit_id": event.base_edit_id,
            "merged": merged,
            "segments": list(event.segments),
            "segment_ids": [s["segment_id"] for s in event.segments],
        }

    def edit_list_versions(self) -> list[dict]:
        with self._lock:
            return [dict(v) for v in self._edit_versions]

    def current_edit_list(self) -> dict | None:
        with self._lock:
            current = self._current_edit()
            if current is None:
                return None
            return dict(current)

    # ------------------------------------------------------------------
    # 教务：原录制记录的班级可见名单
    # ------------------------------------------------------------------

    def set_record_access(
        self,
        controller_id: str,
        screen_id: str,
        interval_seq: int,
        beat: int,
        classroom_ids: Iterable[str] | None = None,
        *,
        granted: bool = True,
        wall_now: int = 0,
    ) -> dict:
        """设置/更新/取消一条原录制记录的班级可见名单。

        classroom_ids 为空 => 仅编辑使用；granted=False => 取消设置，
        记录恢复为「所有班级可用」。
        """
        with self._lock:
            self._require_started()
            self._require_controller(controller_id)
            if not self._has_locked_record(screen_id, interval_seq, beat):
                err = ServiceError(
                    ERR_SEGMENT_SELECTION,
                    "权限只能指向锁定索引中存在的原记录",
                    {
                        "screen_id": screen_id,
                        "interval_seq": interval_seq,
                        "beat": beat,
                    },
                )
                self._reject(wall_now, "set_record_access", err)
                raise err
            ids = tuple(sorted(set(classroom_ids or ())))
            event = RecordAccessSet(
                event_id=self._next_event_id(),
                wall_at=wall_now,
                screen_id=screen_id,
                interval_seq=interval_seq,
                beat=beat,
                classroom_ids=ids,
                granted=granted,
            )
            self._record(event)
            return {
                "screen_id": screen_id,
                "interval_seq": interval_seq,
                "beat": beat,
                "classroom_ids": list(ids),
                "granted": granted,
            }

    def record_access(self) -> dict:
        with self._lock:
            return {
                f"{screen}|{interval}|{beat}": {
                    "classroom_ids": sorted(classrooms),
                }
                for (screen, interval, beat), (classrooms, granted)
                in sorted(self._record_access.items())
                if granted
            }

    def _record_available(self, selection: Selection, classroom_id: str) -> bool:
        """权限只按选中的原记录判断，同文条目可有不同权限。"""
        facts = self._screen_facts(selection.screen_id, selection.interval_seq)
        for fact in facts:
            beat = fact.proof.beat
            if not (selection.beat_start <= beat < selection.beat_end):
                continue
            key = (selection.screen_id, selection.interval_seq, beat)
            access = self._record_access.get(key)
            if access is None:
                continue                       # 未设名单：所有班级可用
            classrooms, granted = access
            if not granted:
                continue                       # 空名单：仅供编辑使用
            if classroom_id in classrooms:
                continue                       # 名单内的班级可用
            return False
        return True

    # ------------------------------------------------------------------
    # 助教：为指定班级发布当前剪辑单
    # ------------------------------------------------------------------

    def publish_review(
        self,
        classroom_id: str,
        *,
        wall_now: int = 0,
    ) -> dict:
        with self._lock:
            self._require_started()
            if not self._locked:
                err = ServiceError(
                    ERR_EDIT_NOT_LOCKED,
                    "只能发布已锁定录制的剪辑单",
                )
                self._reject(wall_now, "publish_review", err)
                raise err
            current = self._current_edit()
            if current is None:
                err = ServiceError(
                    ERR_PUBLISH_EMPTY,
                    "尚无剪辑单可供发布",
                )
                self._reject(wall_now, "publish_review", err)
                raise err
            segments = self._current_segments()
            if not segments:
                err = ServiceError(
                    ERR_PUBLISH_EMPTY,
                    "当前剪辑单为空，不能发布",
                )
                self._reject(wall_now, "publish_review", err)
                raise err
            for segment in segments:
                if not self._record_available(segment.selection, classroom_id):
                    err = ServiceError(
                        ERR_PUBLISH_UNAVAILABLE,
                        "剪辑单中有条目对该班级不可用，整个复习版不发布",
                        {
                            "classroom_id": classroom_id,
                            "segment_id": segment.segment_id,
                            "selection": segment.selection.to_dict(),
                        },
                    )
                    self._reject(wall_now, "publish_review", err)
                    raise err

            # 发布编号按班级独立递增；失败不占号，取消权限也不回收。
            next_id = 1 + sum(
                1 for p in self._publications if p["classroom_id"] == classroom_id
            )
            event = ReviewPublished(
                event_id=self._next_event_id(),
                wall_at=wall_now,
                publish_id=next_id,
                classroom_id=classroom_id,
                edit_id=current["edit_id"],
                segments=tuple(segment.to_dict() for segment in segments),
            )
            self._record(event)
            return self._publish_result(self._publish_by_class[(classroom_id, next_id)])

    def _publish_result(self, record: dict) -> dict:
        return {
            "schema": "classroom-review-publication/1",
            "publish_id": record["publish_id"],
            "classroom_id": record["classroom_id"],
            "edit_id": record["edit_id"],
            "segments": list(record["segments"]),
        }

    def publication(self, classroom_id: str, publish_id: int) -> dict:
        with self._lock:
            return self._publish_result(self._publication_record(classroom_id, publish_id))

    def _publication_record(self, classroom_id: str, publish_id: int) -> dict:
        record = self._publish_by_class.get((classroom_id, publish_id))
        if record is None:
            raise ServiceError(
                ERR_PUBLISH_UNKNOWN,
                "该班级不存在此发布编号",
                {"classroom_id": classroom_id, "publish_id": publish_id},
            )
        return record

    # ------------------------------------------------------------------
    # 学生：按班级与发布编号领取复习版（内容/顺序固定，权限实时校验）
    # ------------------------------------------------------------------

    def fetch_review(
        self, classroom_id: str, publish_id: int, *, wall_now: int = 0
    ) -> dict:
        with self._lock:
            wall_at = wall_now
            self._require_started()
            record = self._publication_record(classroom_id, publish_id)
            availability = []
            for entry in record["segments"]:
                segment = segment_from_any(entry)
                if not self._record_available(segment.selection, classroom_id):
                    availability.append(segment.segment_id)
            if availability:
                err = ServiceError(
                    ERR_REVIEW_RETRACTED,
                    "复习版涉及的录制记录已被收回权限，整份复习版拒绝领取",
                    {
                        "classroom_id": classroom_id,
                        "publish_id": publish_id,
                        "segment_ids": availability,
                    },
                )
                self._reject(wall_at, "fetch_review", err)
                raise err
            return {
                "schema": "classroom-review/1",
                "classroom_id": classroom_id,
                "publish_id": publish_id,
                "edit_id": record["edit_id"],
                "segments": [
                    {
                        "segment_id": entry["segment_id"],
                        "selection": dict(entry["selection"]),
                        "items": self._review_items(entry["selection"]),
                    }
                    for entry in record["segments"]
                ],
            }

    def _review_items(self, selection_dict: dict) -> list[dict]:
        """复习版播放内容：选段命中范围内的原字幕/投影条目（有序）。"""
        selection = segment_from_any(
            {"segment_id": 1, "selection": selection_dict}
        ).selection
        facts = sorted(
            (
                f
                for f in self._screen_facts(selection.screen_id, selection.interval_seq)
                if selection.beat_start <= f.proof.beat < selection.beat_end
            ),
            key=lambda f: f.proof.beat,
        )
        return [
            {
                "screen_id": f.screen_id,
                "interval_seq": f.proof.interval_seq,
                "beat": f.proof.beat,
                "classroom_clock": f.proof.clock,
                "kind": f.content.kind,
                "content_id": f.content.content_id,
                "text": f.content.text,
                "source": f.content.source,
            }
            for f in facts
        ]

    def _reject(self, wall_at: int, command: str, err: ServiceError) -> None:
        self.store.append_rejection(
            {
                "wall_at": wall_at,
                "command": command,
                "error_code": err.code,
                "message": err.message,
                "details": err.details,
            }
        )

    def _record(self, event: Event) -> None:
        # 先落盘再改内存；两条命令之间的状态迁移始终在服务锁内完成。
        with self._lock:
            self.store.append(event)
            self._apply(event)

    # ------------------------------------------------------------------
    # 课堂生命周期与课堂钟控制
    # ------------------------------------------------------------------

    def start_class(
        self,
        classroom_id: str,
        wall_now: int,
        screens: dict[str, str],
        controllers: tuple[str, ...] = ("director",),
    ) -> ClassStarted:
        if self._clock is not None:
            raise ServiceError(ERR_ALREADY_STARTED, "课堂已存在，不能重复开始")
        payload = {
            sid: {"device_id": dev, "epoch": 1}
            for sid, dev in sorted(screens.items())
        }
        payload["_controllers"] = list(controllers)
        event = ClassStarted(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            classroom_id=classroom_id,
            screens=payload,
        )
        self._record(event)
        return event

    @_serialized
    def pause(self, controller_id: str, wall_now: int) -> ClockPaused:
        self._require_started()
        self._require_unlocked()
        self._require_controller(controller_id)
        if not self._clock.running:
            err = ServiceError(ERR_CLOCK_STATE, "课堂钟已处于暂停状态")
            self._reject(wall_now, "pause", err)
            raise err
        frozen = self._clock.reading(wall_now)
        event = ClockPaused(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            frozen_clock=frozen,
        )
        self._record(event)  # 状态迁移只在 _apply 中发生
        return event

    @_serialized
    def resume(self, controller_id: str, wall_now: int) -> ClockResumed:
        self._require_started()
        self._require_unlocked()
        self._require_controller(controller_id)
        if self._clock.running:
            err = ServiceError(ERR_CLOCK_STATE, "课堂钟已处于运行状态")
            self._reject(wall_now, "resume", err)
            raise err
        frozen = self._clock.reading(wall_now)
        event = ClockResumed(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            interval_seq=self._clock.current_interval_seq() + 1,
            resumed_clock=frozen,
        )
        self._record(event)
        return event

    # ------------------------------------------------------------------
    # 设备切换（双屏独立，epoch fencing）
    # ------------------------------------------------------------------

    @_serialized
    def switch_device(
        self,
        controller_id: str,
        screen_id: str,
        new_device_id: str,
        wall_now: int,
        reason: str = "backup",
    ) -> DeviceSwitched:
        self._require_started()
        self._require_unlocked()
        self._require_controller(controller_id)
        current = self._current(screen_id)
        if new_device_id == current.device_id:
            err = ServiceError(
                ERR_CLOCK_STATE, "备份设备与当前设备相同，无需切换"
            )
            self._reject(wall_now, "switch_device", err)
            raise err
        event = DeviceSwitched(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            screen_id=screen_id,
            old_device_id=current.device_id,
            new_device_id=new_device_id,
            old_epoch=current.epoch,
            new_epoch=current.epoch + 1,
            clock=self._clock.reading(wall_now),
            reason=reason,
        )
        self._record(event)
        return event

    # ------------------------------------------------------------------
    # 证据校验：直播与迟到补送共用
    # ------------------------------------------------------------------

    def _interval_for_proof(self, proof: Proof) -> Interval:
        if not 1 <= proof.interval_seq <= len(self._clock.intervals):
            raise ServiceError(
                ERR_PROOF_LOCATION,
                "证据引用了不存在的课堂区间",
                {"interval_seq": proof.interval_seq},
            )
        return self._clock.get_interval(proof.interval_seq)

    def _check_epoch_active(
        self, screen_id: str, proof: Proof
    ) -> Assignment:
        stack = self._assignments.get(screen_id)
        if not stack:
            raise ServiceError(ERR_UNKNOWN_SCREEN, f"未知屏幕 {screen_id}")
        match = next((a for a in stack if a.epoch == proof.epoch), None)
        if match is None or match.device_id != proof.device_id:
            raise ServiceError(
                ERR_PROOF_EPOCH,
                "设备在该屏幕上没有对应授权代次",
                {"device_id": proof.device_id, "epoch": proof.epoch},
            )
        idx = stack.index(match)
        wall_until = (
            stack[idx + 1].wall_from if idx + 1 < len(stack) else None
        )
        if proof.wall_saved_at < match.wall_from or (
            wall_until is not None and proof.wall_saved_at >= wall_until
        ):
            raise ServiceError(
                ERR_PROOF_EPOCH,
                "证据保存时刻不在该设备授权代次的生效窗口内",
                {
                    "epoch": proof.epoch,
                    "wall_saved_at": proof.wall_saved_at,
                    "active_from": match.wall_from,
                    "active_until": wall_until,
                },
            )
        return match

    def _validate_proof(
        self,
        screen_id: str,
        content: Content,
        proof: Proof,
        wall_now: int,
        *,
        live: bool,
    ) -> Interval:
        self._require_started()
        if live:
            self._require_unlocked()
            # 直播路径先判定现场状态与 fencing，给出最贴切的拒绝原因
            if not self._clock.running:
                raise ServiceError(
                    ERR_LIVE_WHILE_PAUSED,
                    "直播暂停期间不接受新的直播显示",
                )
            current = self._current(screen_id)
            if (
                current.device_id != proof.device_id
                or current.epoch != proof.epoch
            ):
                raise ServiceError(
                    ERR_DEVICE_FENCED,
                    "旧设备不能发起新直播内容",
                    {
                        "device_id": proof.device_id,
                        "current_device_id": current.device_id,
                    },
                )

        # 1) 内容指纹（最先校验，任何篡改都直接拒绝）
        if proof_digest(content, proof) != proof.digest:
            raise ServiceError(ERR_PROOF_DIGEST, "证据指纹与内容不符")

        # 2) 区间与课堂钟范围
        interval = self._interval_for_proof(proof)
        clock_upper = (
            interval.end
            if interval.end is not None
            else (self._lock_clock if self._locked else self._clock.reading(wall_now))
        )
        if not (interval.start <= proof.clock <= clock_upper):
            raise ServiceError(
                ERR_PROOF_LOCATION,
                "证据课堂钟读数超出其声明区间的范围",
                {
                    "interval_seq": proof.interval_seq,
                    "clock": proof.clock,
                    "allowed": [interval.start, clock_upper],
                },
            )

        # 3) 墙上保存时间范围（暂停期没有新事实；锁定窗口外的事实不收）
        # 先做「锁定窗口」这一最具业务含义的判定
        if self._locked and proof.wall_saved_at > self._lock_wall:
            raise ServiceError(
                ERR_AFTER_LOCK_WINDOW,
                "材料无法证明在锁定前已被播放",
                {"wall_saved_at": proof.wall_saved_at, "lock_wall": self._lock_wall},
            )
        wall_upper = (
            interval.wall_end
            if interval.wall_end is not None
            else (self._lock_wall if self._locked else wall_now)
        )
        if proof.wall_saved_at < interval.wall_start:
            raise ServiceError(
                ERR_PROOF_LOCATION,
                "证据保存时刻早于该区间开始时间",
            )
        if proof.wall_saved_at > wall_upper:
            raise ServiceError(
                ERR_PROOF_LOCATION,
                "证据保存时刻晚于区间/当前时间",
            )
        if proof.wall_saved_at > wall_now:
            raise ServiceError(ERR_PROOF_LOCATION, "证据保存时刻晚于送达时刻")

        # 4) 授权代次 fencing（迟到路径必须落在该设备当时的授权窗口内）
        if not live:
            self._check_epoch_active(screen_id, proof)

        # 5) 去重（先于 save_seq，重复送达同一证据应判重而非判重放攻击）
        if proof.digest in self._digests:
            raise ServiceError(
                ERR_PROOF_DUPLICATE, "该证据对应的事实已收录"
            )
        key = (screen_id, proof.interval_seq)
        if proof.beat in self._facts.get(key, {}):
            raise ServiceError(
                ERR_PROOF_DUPLICATE,
                "同一屏幕同一区间的拍号已被占用",
                {"beat": proof.beat},
            )

        # 6) 防重放：同一设备的 save_seq 不得重复使用。
        # 注意不要求严格连续——设备断网期间可能产生未送达的本地保存，
        # 跳号是正常的；真正的重放攻击表现为同一序号再次出现。
        used_seqs = self._device_save_seq.setdefault(proof.device_id, set())
        if proof.save_seq in used_seqs:
            raise ServiceError(
                ERR_PROOF_SAVE_SEQ,
                "设备保存序列号重复使用，疑似重放",
                {"save_seq": proof.save_seq},
            )

        # 7) 同区间拍号与课堂钟必须同序（不允许用新时钟改写旧顺序）
        existing = list(self._facts.get(key, {}).values())
        for other in existing:
            if other.proof.beat < proof.beat and other.proof.clock > proof.clock:
                raise ServiceError(
                    ERR_PROOF_ORDER,
                    "拍号靠前的事实课堂钟反而更晚，顺序冲突",
                )
            if other.proof.beat > proof.beat and other.proof.clock < proof.clock:
                raise ServiceError(
                    ERR_PROOF_ORDER,
                    "拍号靠后的事实课堂钟反而更早，顺序冲突",
                )
        if proof.beat <= 0:
            raise ServiceError(ERR_PROOF_LOCATION, "拍号必须为正整数")

        # 8) 直播专属：当前区间、当下时钟与下一拍
        if live:
            if proof.interval_seq != self._clock.current_interval_seq():
                raise ServiceError(
                    ERR_PROOF_LOCATION, "直播事实必须属于当前开放区间"
                )
            if proof.clock != self._clock.reading(wall_now):
                raise ServiceError(
                    ERR_LIVE_CLOCK,
                    "直播事实的课堂钟与服务时钟不一致",
                    {
                        "proof_clock": proof.clock,
                        "service_clock": self._clock.reading(wall_now),
                    },
                )
            expected_beat = max(self._facts.get(key, {}).keys(), default=0) + 1
            if proof.beat != expected_beat:
                raise ServiceError(
                    ERR_LIVE_BEAT,
                    "直播拍号不是当前区间的下一拍",
                    {"expected": expected_beat, "got": proof.beat},
                )
        return interval

    def _make_fact(
        self,
        screen_id: str,
        content: Content,
        proof: Proof,
        wall_now: int,
        *,
        live: bool,
    ) -> DisplayFact:
        interval = self._validate_proof(screen_id, content, proof, wall_now, live=live)
        late = interval.end is not None and not live
        return DisplayFact(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            screen_id=screen_id,
            content=content,
            proof=proof,
            delivered_wall_at=wall_now,
            late=late,
            post_lock=self._locked,
        )

    # ------------------------------------------------------------------
    # 直播显示（在线提交 / 投影推送，走现行切屏操作）
    # ------------------------------------------------------------------

    @_serialized
    def display(
        self,
        screen_id: str,
        content: Content,
        proof: Proof,
        wall_now: int,
    ) -> DisplayFact:
        try:
            self._require_started()
            self._require_unlocked()
            fact = self._make_fact(screen_id, content, proof, wall_now, live=True)
        except ServiceError as err:
            self._reject(wall_now, "display", err)
            raise
        self._record(fact)
        return fact

    # ------------------------------------------------------------------
    # 迟到材料：暂停前/锁定前已保存，恢复后或锁定后才送达
    # ------------------------------------------------------------------

    @_serialized
    def deliver_late(
        self,
        screen_id: str,
        content: Content,
        proof: Proof,
        wall_now: int,
    ) -> DisplayFact | dict:
        """返回 DisplayFact（锁定前补录/锁定后有效补充）或拒绝记录 dict。"""
        try:
            self._require_started()
            fact = self._make_fact(screen_id, content, proof, wall_now, live=False)
        except ServiceError as err:
            self._reject(wall_now, "deliver_late", err)
            raise
        self._record(fact)
        if fact.post_lock:
            return self._write_supplement(fact)
        return fact

    # ------------------------------------------------------------------
    # 锁定与补充记录
    # ------------------------------------------------------------------

    @_serialized
    def lock(self, controller_id: str, wall_now: int) -> RecordingLocked:
        self._require_started()
        self._require_unlocked()
        self._require_controller(controller_id)
        index = build_recording_index(self._events)
        digest = index_digest(index)
        event = RecordingLocked(
            event_id=self._next_event_id(),
            wall_at=wall_now,
            clock=self._clock.reading(wall_now),
            index_digest=digest,
        )
        self._record(event)
        self._write_index_artifacts(index, digest)
        return event

    def _index_path(self) -> str:
        return os.path.join(self.data_dir, f"{self._classroom_id}.index.json")

    def _index_digest_path(self) -> str:
        return self._index_path() + ".sha256"

    def _write_index_artifacts(self, index: dict, digest: str) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self._index_path(), "w", encoding="utf-8") as fh:
            fh.write(canonical_json(index))
        with open(self._index_digest_path(), "w", encoding="utf-8") as fh:
            fh.write(digest + "\n")

    def _list_supplement_files(self) -> list[str]:
        if not self._classroom_id or not os.path.isdir(self.data_dir):
            return []
        prefix = f"{self._classroom_id}.supplement-"
        return sorted(
            f
            for f in os.listdir(self.data_dir)
            if f.startswith(prefix) and f.endswith(".json")
        )

    def _write_supplement(self, fact: DisplayFact) -> dict:
        self._supplement_counter += 1
        record = {
            "schema": "classroom-supplement/1",
            "classroom_id": self._classroom_id,
            "supplement_seq": self._supplement_counter,
            "original_index_digest": self._lock_digest,
            "reason": "迟到材料经证据校验可证明在锁定前已播放，原索引不覆盖",
            "fact": {
                "event_id": fact.event_id,
                "screen_id": fact.screen_id,
                "interval_seq": fact.proof.interval_seq,
                "beat": fact.proof.beat,
                "classroom_clock": fact.proof.clock,
                "wall_saved_at": fact.proof.wall_saved_at,
                "delivered_wall_at": fact.delivered_wall_at,
                "device_id": fact.proof.device_id,
                "epoch": fact.proof.epoch,
                "content": fact.content.to_dict(),
                "proof_digest": fact.proof.digest,
            },
        }
        path = os.path.join(
            self.data_dir,
            f"{self._classroom_id}.supplement-{self._supplement_counter:03d}.json",
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(canonical_json(record))
        return {"supplement": record, "path": path}

    # ------------------------------------------------------------------
    # 直播视图
    # ------------------------------------------------------------------

    def live_view(self, wall_now: int) -> dict:
        self._require_started()
        reading = self._clock.reading(wall_now)
        screens_view: dict = {}
        for screen_id, view in self._live_view.items():
            screens_view[screen_id] = {
                "device_id": view["device_id"],
                "epoch": view["epoch"],
                "state": "paused-frozen" if not self._clock.running else "live",
                "current_content": view["current_content"],
                "last_beat": view["last_beat"],
                "last_event_id": view["last_event_id"],
            }
        return {
            "classroom_id": self._classroom_id,
            "wall_now": wall_now,
            "classroom_clock": reading,
            "clock_state": "paused" if not self._clock.running else "running",
            "current_interval_seq": self._clock.current_interval_seq(),
            "recording_locked": self._locked,
            "screens": screens_view,
        }

    def recording_index(self) -> dict:
        return build_recording_index(self._events)

    def supplements(self) -> list[dict]:
        records = []
        for name in self._list_supplement_files():
            with open(os.path.join(self.data_dir, name), encoding="utf-8") as fh:
                records.append(json.loads(fh.read()))
        return records
