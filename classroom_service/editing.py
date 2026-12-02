"""复习剪辑单的值对象与三方合并。

剪辑单是一个有序的片段列表。每个片段有本课堂内唯一的编号（segment_id），
并引用锁定索引中的一段素材：

    (screen_id, interval_seq, beat_start, beat_end)

拍号区间是**左闭右开**的，且必须至少命中原索引中的一条记录。
同一段原素材可以被多个片段分别引用（各次拥有独立编号）。

合并采用「出发版本 / 当前版本 / 本次提交」三方合并：
- 同一片段的选段两方改成相同结果时只生效一次；
- 同一片段两方改成不同结果、删除对修改等属于冲突；
- 顺序按对约束收集，再取字典序最小的拓扑序。

本模块不接触服务状态，也不校验素材是否存在；素材是否存在由服务拿锁定索引判断。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Iterable, Mapping


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True, order=True)
class Selection:
    """锁定索引中的一段素材：某屏幕、某运行区间、左闭右开的一段拍号。"""

    screen_id: str
    interval_seq: int
    beat_start: int       # 包含
    beat_end: int         # 不包含

    def to_dict(self) -> dict:
        return {
            "screen_id": self.screen_id,
            "interval_seq": self.interval_seq,
            "beat_start": self.beat_start,
            "beat_end": self.beat_end,
        }


@dataclass(frozen=True)
class Segment:
    segment_id: int
    selection: Selection

    def to_dict(self) -> dict:
        return {
            "segment_id": self.segment_id,
            "selection": self.selection.to_dict(),
        }


def segment_from_any(obj) -> Segment:
    """接受 Segment 或剪辑单 JSON 片段（也接受扁平写法）。"""
    if isinstance(obj, Segment):
        return obj
    if not isinstance(obj, Mapping):
        raise ValueError(f"片段必须是对象，实际为 {type(obj).__name__}")

    sid = obj.get("segment_id", obj.get("id"))
    sel = obj.get("selection")
    if sel is None:
        sel = obj
    if not isinstance(sel, Mapping):
        raise ValueError("selection 必须是对象")
    screen = sel.get("screen_id", sel.get("screen"))
    interval = sel.get("interval_seq", sel.get("interval"))
    start = sel.get(
        "beat_start",
        sel.get("start_beat", sel.get("start", sel.get("from_beat"))),
    )
    end = sel.get(
        "beat_end",
        sel.get("end_beat", sel.get("end", sel.get("to_beat"))),
    )
    if screen is None or interval is None or start is None or end is None:
        raise ValueError("选段必须包含 screen_id/interval_seq/beat_start/beat_end")
    if isinstance(sid, bool) or not isinstance(sid, int):
        raise ValueError("segment_id 必须是正整数")
    if isinstance(interval, bool) or not isinstance(interval, int):
        raise ValueError("interval_seq 必须是正整数")
    if isinstance(start, bool) or not isinstance(start, int):
        raise ValueError("beat_start 必须是正整数")
    if isinstance(end, bool) or not isinstance(end, int):
        raise ValueError("beat_end 必须是正整数")
    if not isinstance(screen, str) or not screen:
        raise ValueError("screen_id 必须是非空字符串")
    return Segment(
        segment_id=sid,
        selection=Selection(
            screen_id=screen,
            interval_seq=interval,
            beat_start=start,
            beat_end=end,
        ),
    )


def segments_to_dicts(segments: Iterable[Segment]) -> list[dict]:
    return [segment.to_dict() for segment in segments]


# ---------------------------------------------------------------------------
# 合并结果
# ---------------------------------------------------------------------------

# 冲突原因码（服务会把它们放进 ServiceError.details）
CONFLICT_DIVERGENT_SELECTION = "DIVERGENT_SELECTION"
CONFLICT_DELETE_VS_MODIFY = "DELETE_VS_MODIFY"
CONFLICT_DELETE_VS_REORDER = "DELETE_VS_REORDER"
CONFLICT_ORDER_INCOMPATIBLE = "ORDER_INCOMPATIBLE"
CONFLICT_ORDER_CYCLE = "ORDER_CYCLE"


@dataclass(frozen=True)
class MergeConflict:
    reason: str
    segment_ids: tuple[int, ...]
    detail: str

    def to_dict(self) -> dict:
        return {
            "reason": self.reason,
            "segment_ids": list(self.segment_ids),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MergeResult:
    segments: tuple[Segment, ...]
    conflicts: tuple[MergeConflict, ...]

    @property
    def ok(self) -> bool:
        return not self.conflicts


def _by_id(segments: Iterable[Segment]) -> dict[int, Segment]:
    return {segment.segment_id: segment for segment in segments}


def _order(segments: Iterable[Segment]) -> dict[int, int]:
    return {
        segment.segment_id: pos
        for pos, segment in enumerate(segments)
    }


def _rel(order: dict[int, int], a: int, b: int) -> int:
    """返回 -1 表示 a 在 b 前，+1 表示 a 在 b 后。"""
    return -1 if order[a] < order[b] else 1


def _add_edge(edges: dict[int, set[int]], rel: int, a: int, b: int) -> None:
    if rel < 0:
        edges[a].add(b)
    else:
        edges[b].add(a)


def _scc_cycle_nodes(edges: dict[int, set[int]]) -> list[int]:
    """Tarjan：返回处于环中的节点（用于冲突报告的片段编号）。"""
    index = 0
    indices: dict[int, int] = {}
    low: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    cycle_nodes: set[int] = set()

    def strongconnect(v: int) -> None:
        nonlocal index
        indices[v] = low[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in edges.get(v, ()):
            if w not in indices:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp: list[int] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or (len(comp) == 1 and v in edges.get(v, ())):
                cycle_nodes.update(comp)

    for v in sorted(edges):
        if v not in indices:
            strongconnect(v)
    return sorted(cycle_nodes)


def _topological_lexicographic(
    nodes: Iterable[int], edges: dict[int, set[int]]
) -> list[int] | None:
    """取片段编号序列字典序最小的拓扑序；有环返回 None。"""
    indegree = {node: 0 for node in nodes}
    for source, targets in edges.items():
        for target in targets:
            indegree[target] += 1

    ready = [node for node in indegree if indegree[node] == 0]
    heapq.heapify(ready)
    order: list[int] = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for target in edges.get(node, ()):
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(ready, target)
    if len(order) != len(indegree):
        return None
    return order


def merge_edit_lists(
    base: Iterable[Segment],
    ours: Iterable[Segment],
    theirs: Iterable[Segment],
) -> MergeResult:
    """三方合并剪辑单。

    base  = 出发版本（提交方下载的版本）
    ours  = 服务当前版本（已包含出发版本以来其他人的提交）
    theirs= 本次提交的编辑后列表
    """
    base = tuple(base)
    ours = tuple(ours)
    theirs = tuple(theirs)
    bmap, omap, tmap = _by_id(base), _by_id(ours), _by_id(theirs)
    base_ids = set(bmap)

    conflicts: list[MergeConflict] = []
    retained: dict[int, Segment] = {}

    # ---- 1. 选段三方合并（按片段编号） --------------------------------
    for sid in sorted(set(bmap) | set(omap) | set(tmap)):
        b, o, t = bmap.get(sid), omap.get(sid), tmap.get(sid)
        if b is None:
            if o is None and t is None:
                continue
            if o is None:
                retained[sid] = t                      # 仅本次提交新增
            elif t is None:
                retained[sid] = o                      # 当前版本新增，提交沿用
            elif o.selection == t.selection:
                retained[sid] = o                      # 两方相同新增：只生效一次
            else:
                conflicts.append(MergeConflict(
                    CONFLICT_DIVERGENT_SELECTION,
                    (sid,),
                    "两方用同一编号新增了不同选段",
                ))
            continue

        if o is None and t is None:
            continue                                   # 两方都删除
        if o is None:
            if t.selection == b.selection:
                continue                               # 一方删除、一方未改：删除生效
            conflicts.append(MergeConflict(
                CONFLICT_DELETE_VS_MODIFY,
                (sid,),
                "一方删除片段，另一方修改了它的选段",
            ))
            continue
        if t is None:
            if o.selection == b.selection:
                continue
            conflicts.append(MergeConflict(
                CONFLICT_DELETE_VS_MODIFY,
                (sid,),
                "一方删除片段，另一方修改了它的选段",
            ))
            continue
        if o.selection == t.selection:
            retained[sid] = o                          # 相同修改只生效一次
        elif o.selection == b.selection:
            retained[sid] = t                          # 仅提交方修改
        elif t.selection == b.selection:
            retained[sid] = o                          # 仅当前版本修改
        else:
            conflicts.append(MergeConflict(
                CONFLICT_DIVERGENT_SELECTION,
                (sid,),
                "两方都把同一片段改成了不同选段",
            ))

    # ---- 2. 删除 vs 与旧片段互换先后 -----------------------------------
    # 若一方（deleter）删掉了旧片段 X，而另一方（keeper）的稿中仍有 X，
    # 且 keeper 相对出发版本把 X 与另一条仍在 keeper 稿中的旧片段互换了先后，
    # 则无法判断删除是否已经被这次互换取代 -> 冲突。
    border = _order(base)
    for deleter, keeper_draft in ((omap, theirs), (tmap, ours)):
        korder = _order(keeper_draft)
        for sid in sorted(base_ids):
            if sid in deleter or sid not in korder:
                continue
            for other in sorted(base_ids):
                if other == sid or other not in korder:
                    continue
                if _rel(korder, sid, other) != _rel(border, sid, other):
                    conflicts.append(MergeConflict(
                        CONFLICT_DELETE_VS_REORDER,
                        tuple(sorted((sid, other))),
                        "一方删除片段，另一方把它与仍在稿中的旧片段互换了先后",
                    ))

    if conflicts:
        return MergeResult((), tuple(_dedupe_conflicts(conflicts)))

    # ---- 3. 顺序约束 ----------------------------------------------------
    nodes = sorted(retained)
    edges: dict[int, set[int]] = {node: set() for node in nodes}
    border = _order(base)
    oorder = _order(ours)
    torder = _order(theirs)

    for i, a in enumerate(nodes):
        for b in nodes[i + 1:]:
            in_base = a in border and b in border
            in_ours = a in oorder and b in oorder
            in_theirs = a in torder and b in torder

            if in_base and in_ours and in_theirs:
                rb, ro, rt = (
                    _rel(border, a, b),
                    _rel(oorder, a, b),
                    _rel(torder, a, b),
                )
                changed_ours = ro != rb
                changed_theirs = rt != rb
                if changed_ours and changed_theirs:
                    if ro != rt:
                        conflicts.append(MergeConflict(
                            CONFLICT_ORDER_INCOMPATIBLE,
                            (a, b),
                            "两方相对出发版本改变了同一对片段的先后，且结果不同",
                        ))
                    else:
                        _add_edge(edges, ro, a, b)     # 相同的顺序改动只生效一次
                elif changed_ours:
                    _add_edge(edges, ro, a, b)
                elif changed_theirs:
                    _add_edge(edges, rt, a, b)
                else:
                    _add_edge(edges, rb, a, b)         # 两方都沿用
            elif in_ours and in_theirs:
                # 至少一方不在出发版本中：两方都见过这一对，顺序须一致。
                ro, rt = _rel(oorder, a, b), _rel(torder, a, b)
                if ro != rt:
                    conflicts.append(MergeConflict(
                        CONFLICT_ORDER_INCOMPATIBLE,
                        (a, b),
                        "两方都见过这两个片段，但给出的先后不同",
                    ))
                else:
                    _add_edge(edges, ro, a, b)
            elif in_ours:
                _add_edge(edges, _rel(oorder, a, b), a, b)
            elif in_theirs:
                _add_edge(edges, _rel(torder, a, b), a, b)
            elif in_base:
                # 理论上不会出现在保留下来的旧片段对上，保留作兜底。
                _add_edge(edges, _rel(border, a, b), a, b)
            # 否则：两段各自来自一方，双方都未同时见过，无硬性约束。

    if conflicts:
        return MergeResult((), tuple(_dedupe_conflicts(conflicts)))

    topo = _topological_lexicographic(nodes, edges)
    if topo is None:
        cycle = _scc_cycle_nodes(edges)
        ids = tuple(cycle) if cycle else tuple(nodes)
        conflicts.append(MergeConflict(
            CONFLICT_ORDER_CYCLE,
            ids,
            "先后关系形成环，无法同时满足",
        ))
        return MergeResult((), tuple(conflicts))

    return MergeResult(tuple(retained[sid] for sid in topo), ())


def _dedupe_conflicts(conflicts: list[MergeConflict]) -> list[MergeConflict]:
    seen: set[tuple] = set()
    out: list[MergeConflict] = []
    for conflict in conflicts:
        key = (conflict.reason, conflict.segment_ids, conflict.detail)
        if key in seen:
            continue
        seen.add(key)
        out.append(conflict)
    return out
