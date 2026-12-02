"""课堂服务：命令处理 + 事件重放 + 证据校验 + 锁定/补充记录。

所有状态迁移都先落事件日志再更新内存，重启后从日志完整重建，
因此索引永远不会「以当前设备和最新时钟重新解释」较早的事实——
事实的位置在它被接受时就由证据固定下来。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from .clock import ClassroomClock, Interval
from .content import Content
from .events import (
    ClassStarted,
    ClockPaused,
    ClockResumed,
    DeviceSwitched,
    DisplayFact,
    Event,
    Proof,
    RecordingLocked,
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


@dataclass
class Assignment:
    device_id: str
    epoch: int
    wall_from: int          # 该代次生效的墙上时间
    clock_at_switch: int


class ClassroomService:
    def __init__(self, store: EventStore, data_dir: str | None = None):
        self.store = store
        self.data_dir = data_dir or os.path.dirname(os.path.abspath(store.path))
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
        self._reload()

    # ------------------------------------------------------------------
    # 重放与恢复
    # ------------------------------------------------------------------

    def _reload(self) -> None:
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
