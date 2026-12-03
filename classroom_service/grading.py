"""作业双评流程的值对象、状态投影与定分规则（纯函数，不落盘、不读服务）。

流程事实全部由 ``gradebook.GradebookCoordinator`` 写入事件日志后重放得到；
本模块只回答两类问题：

1. 一对评分在各评分项上如何定分（不超差 -> 平均分向下取整；超差 -> 待仲裁）；
2. 一份作业当前的完整状态：两个槽位的有效指派/评分、当前评分对令牌、
   争议项、仲裁裁决与最终分项成绩。

匿名边界由协调器的视图方法保证：本模块的投影同时供教务审计（含身份）
与评阅/仲裁/作者视图（经协调器裁掉身份字段）使用。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .index import canonical_json

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

BATCH_REGISTERED = "registered"   # 已登记，尚未开始评阅
BATCH_GRADING = "grading"         # 已开始评阅：作业/作者/规则固定

APPT_ACTIVE = "active"
APPT_INVALIDATED = "invalidated"

KIND_REVIEW = "review"
KIND_ARBITRATION = "arbitration"

# 指派失效原因
REASON_RECUSAL_ADDED = "RECUSAL_ADDED"        # 新增回避命中
REASON_BASE_PAIR_BROKEN = "BASE_PAIR_BROKEN"  # 仲裁依据的评分对被打破

PAIR_SCHEMA = "grading-pair/1"
REPORT_SCHEMA = "grading-report/1"


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ItemRule:
    """一个评分项的整数满分与允许分差。"""

    item_id: str
    max_score: int
    tolerance: int
    label: str = ""

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "label": self.label,
            "max_score": self.max_score,
            "tolerance": self.tolerance,
        }

    @classmethod
    def from_any(cls, obj) -> "ItemRule":
        if isinstance(obj, cls):
            return obj
        item_id = obj.get("item_id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise GradingSpecError("评分项编号必须是非空字符串", {"item": obj})
        label = obj.get("label", "")
        if label is None:
            label = ""
        if not isinstance(label, str):
            raise GradingSpecError("评分项名称必须是字符串", {"item_id": item_id})
        max_score = obj.get("max_score")
        tolerance = obj.get("tolerance")
        # bool 是 int 的子类，显式排除，避免 True 被当成 1 分。
        if not isinstance(max_score, int) or isinstance(max_score, bool) or max_score <= 0:
            raise GradingSpecError(
                "评分项满分必须是正整数",
                {"item_id": item_id, "max_score": max_score},
            )
        if (
            not isinstance(tolerance, int)
            or isinstance(tolerance, bool)
            or tolerance < 0
        ):
            raise GradingSpecError(
                "允许分差必须是非负整数",
                {"item_id": item_id, "tolerance": tolerance},
            )
        return cls(
            item_id=item_id,
            max_score=max_score,
            tolerance=tolerance,
            label=label,
        )


class GradingSpecError(ValueError):
    """登记内容本身不合法（协调器会转成 ServiceError 并写拒绝审计）。"""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


def strict_int_score(value, *, item_id: str, max_score: int) -> int:
    """校验一个分项分数是 [0, 满分] 内的整数（拒绝布尔值）。"""
    if not isinstance(value, int) or isinstance(value, bool):
        raise GradingSpecError(
            "分项评分必须是整数",
            {"item_id": item_id, "value": value},
        )
    if value < 0 or value > max_score:
        raise GradingSpecError(
            "分项评分必须在零分与满分之间",
            {"item_id": item_id, "score": value, "max_score": max_score},
        )
    return value


def normalize_scores(raw) -> dict[str, int]:
    """接受 {item_id: score} 或 [{"item_id", "score"}, ...]，返回字典。"""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, (list, tuple)):
        out: dict[str, int] = {}
        for entry in raw:
            if not isinstance(entry, dict) or "item_id" not in entry or "score" not in entry:
                raise GradingSpecError("评分必须是 {item_id, score} 列表或字典")
            out[entry["item_id"]] = entry["score"]
        return out
    raise GradingSpecError("评分格式无法识别")


def digest_payload(payload: dict) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def pair_token(*, batch_id: str, work_id: str, item_ids: list[str], sheets: list[dict]) -> str:
    """对「同一对评分」计算稳定令牌。

    sheets 按槽位顺序给出 {"appointment_id", "scores": {item_id: score}}；
    令牌绑定两条指派编号与每个评分项的具体分数，因此替补即使打出完全相同
    的分数，指派编号不同 -> 令牌不同 -> 旧仲裁不可能被新评分对沿用。
    """
    payload = {
        "schema": PAIR_SCHEMA,
        "batch_id": batch_id,
        "work_id": work_id,
        "item_ids": list(item_ids),
        "sheets": [
            {
                "appointment_id": sheet["appointment_id"],
                "scores": {item_id: sheet["scores"][item_id] for item_id in item_ids},
            }
            for sheet in sheets
        ],
    }
    return "pair-" + digest_payload(payload)[:16]


def rules_digest(items: list[dict]) -> str:
    return "rules-" + digest_payload({"schema": "grading-rules/1", "items": items})[:16]


# ---------------------------------------------------------------------------
# 重放状态
# ---------------------------------------------------------------------------

@dataclass
class GradingState:
    """由评阅事件重放得到的全部状态（协调器内部使用，不落盘）。"""

    # batch_id -> {"batch_id","classroom_id","registrar_id","status",
    #              "items":[rule dict...],"works":[work_id...],
    #              "rule_digest","started_wall"}
    batches: dict[str, dict] = field(default_factory=dict)
    # work_id -> {"work_id","batch_id","anon_code","authors":[...],"body"}
    works: dict[str, dict] = field(default_factory=dict)
    # (person_id, author_id) -> True 表示回避关系当前有效
    recusals: dict[tuple[str, str], bool] = field(default_factory=dict)
    recusal_history: list[dict] = field(default_factory=list)
    # appointment_id -> {"id","kind","work_id","person_id","slot","seq",
    #                    "status","reason_code","reason_detail","wall_at"}
    appointments: dict[str, dict] = field(default_factory=dict)
    # review appointment_id -> {"scores": {item_id: int}, "digest",
    #                            "event_id","wall_at"}
    review_scores: dict[str, dict] = field(default_factory=dict)
    # arbitration_id(=appointment_id) -> {"work_id","arbitrator_id","pair_token",
    #   "pair_appointment_ids":[...],"pair_sheets":[...],"disputed_items":[...],
    #   "submission": None | {"scores":{...},"pair_token","digest","event_id",...}}
    arbitrations: dict[str, dict] = field(default_factory=dict)
    # publication_id -> 发布记录（含快照分项、总分、依据链）
    publications: dict[str, dict] = field(default_factory=dict)
    next_review_seq: int = 0
    next_arb_seq: int = 0
    next_publication_seq: int = 0

    # ---- 便捷查询 -------------------------------------------------------

    def active_recusal(self, person_id: str, author_id: str) -> bool:
        return bool(self.recusals.get((person_id, author_id)))

    def active_recusals_for_person(self, person_id: str) -> list[str]:
        return [
            author_id
            for (pid, author_id), active in self.recusals.items()
            if pid == person_id and active
        ]

    def review_appointments_of(self, work_id: str) -> list[dict]:
        return [
            appt
            for appt in self.appointments.values()
            if appt["kind"] == KIND_REVIEW and appt["work_id"] == work_id
        ]

    def slot_current(self, work_id: str, slot: int) -> dict | None:
        """某槽位最新一条评阅指派（含已失效的，供判断替补）。"""
        candidates = [
            appt
            for appt in self.review_appointments_of(work_id)
            if appt["slot"] == slot
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda a: a["seq"])

    def reviewers_ever(self, work_id: str) -> set[str]:
        return {
            appt["person_id"]
            for appt in self.review_appointments_of(work_id)
        }

    def publications_of(self, work_id: str) -> list[dict]:
        return [
            pub
            for pub in self.publications.values()
            if pub["work_id"] == work_id
        ]


# ---------------------------------------------------------------------------
# 投影：一份作业当前的评阅状态与定分
# ---------------------------------------------------------------------------

def _rule_map(work: dict, state: GradingState) -> tuple[list[dict], dict[str, dict]]:
    batch = state.batches[work["batch_id"]]
    items = batch["items"]
    return items, {item["item_id"]: item for item in items}


def work_projection(state: GradingState, work_id: str) -> dict:
    """计算一份作业在当前事件状态下的完整评阅投影。

    返回：
      items            评分规则（有序）
      slots            每个槽位当前指派/评分的采用情况
      pair             当前有效评分对（两条都有效且已交分）或 None
      pair_token       当前评分对令牌（无完整对则 None）
      resolutions      每个评分项的判定（agreed/disputed + 均值/分差）
      disputed_items   超差项（有序）
      arbitration      当前评分对对应的有效仲裁记录（含提交）或 None
      finals           已可采用的最终分项 {item_id: score}
      complete         全部评分项是否都已定分
    """
    work = state.works[work_id]
    items, rule_map = _rule_map(work, state)
    item_ids = [item["item_id"] for item in items]

    slots: dict[int, dict] = {}
    sheets: list[dict] = []
    for slot in (1, 2):
        appt = state.slot_current(work_id, slot)
        slot_view = {
            "slot": slot,
            "appointment_id": appt["id"] if appt else None,
            "reviewer_id": appt["person_id"] if appt else None,
            "status": appt["status"] if appt else None,
            "score": None,
            "score_adopted": False,
        }
        if appt is not None and appt["status"] == APPT_ACTIVE:
            submission = state.review_scores.get(appt["id"])
            if submission is not None:
                scores = {k: int(v) for k, v in submission["scores"].items()}
                slot_view["score"] = scores
                slot_view["score_adopted"] = True
                sheets.append(
                    {"appointment_id": appt["id"], "scores": scores}
                )
        slots[slot] = slot_view

    pair = None
    token = None
    if len(sheets) == 2:
        token = pair_token(
            batch_id=work["batch_id"],
            work_id=work_id,
            item_ids=item_ids,
            sheets=sheets,
        )
        pair = {
            "token": token,
            "sheets": [
                {
                    "appointment_id": sheet["appointment_id"],
                    "scores": {
                        item_id: sheet["scores"][item_id] for item_id in item_ids
                    },
                }
                for sheet in sheets
            ],
        }

    resolutions: dict[str, dict] = {}
    disputed: list[str] = []
    for item in items:
        iid = item["item_id"]
        if len(sheets) != 2:
            resolutions[iid] = {
                "item_id": iid,
                "state": "waiting-pair",
                "diff": None,
                "floor_average": None,
                "final": None,
            }
            continue
        a = sheets[0]["scores"][iid]
        b = sheets[1]["scores"][iid]
        diff = abs(a - b)
        floor_avg = (a + b) // 2
        if diff <= item["tolerance"]:
            resolutions[iid] = {
                "item_id": iid,
                "state": "agreed",
                "scores": [a, b],
                "diff": diff,
                "tolerance": item["tolerance"],
                "floor_average": floor_avg,
                "final": floor_avg,
                "basis_appointment_ids": [
                    sheets[0]["appointment_id"],
                    sheets[1]["appointment_id"],
                ],
            }
        else:
            disputed.append(iid)
            resolutions[iid] = {
                "item_id": iid,
                "state": "disputed",
                "scores": [a, b],
                "diff": diff,
                "tolerance": item["tolerance"],
                "floor_average": floor_avg,
                "final": None,
                "basis_appointment_ids": [
                    sheets[0]["appointment_id"],
                    sheets[1]["appointment_id"],
                ],
            }

    arbitration = None
    if token is not None:
        for arb in state.arbitrations.values():
            appt = state.appointments.get(arb["arbitration_id"])
            if (
                arb["work_id"] == work_id
                and arb["pair_token"] == token
                and appt is not None
                and appt["status"] == APPT_ACTIVE
                and arb.get("submission") is not None
            ):
                arbitration = arb
                break

    finals: dict[str, int] = {}
    for iid, res in resolutions.items():
        if res["state"] == "agreed":
            finals[iid] = res["final"]
        elif res["state"] == "disputed" and arbitration is not None:
            arb_scores = arbitration["submission"]["scores"]
            if iid in arb_scores:
                finals[iid] = int(arb_scores[iid])

    complete = all(iid in finals for iid in item_ids)
    pending = [iid for iid in item_ids if iid not in finals]
    return {
        "work_id": work_id,
        "batch_id": work["batch_id"],
        "anon_code": work["anon_code"],
        "items": items,
        "item_ids": item_ids,
        "slots": slots,
        "pair": pair,
        "pair_token": token,
        "resolutions": resolutions,
        "disputed_items": disputed,
        "arbitration": arbitration,
        "finals": finals,
        "complete": complete,
        "pending_items": pending,
    }


# ---------------------------------------------------------------------------
# 发布依据链校验（领取时实时重算，不依赖发布时的缓存状态）
# ---------------------------------------------------------------------------

def check_publication_basis(state: GradingState, pub: dict) -> list[dict]:
    """返回发布记录中已失效的依据列表；空列表表示该编号当前可领取。

    校验沿依据链展开：评阅依据要求指派仍有效且评分仍在；
    仲裁依据要求仲裁指派有效、裁决已提交，且其所绑定的评分对
    两条评阅指派仍然有效（级联作废在事件层已保证，这里再守一道）。
    """
    invalid: list[dict] = []
    for ref in pub.get("basis_refs", ()):  # type: ignore[union-attr]
        kind = ref["kind"]
        appt_id = ref["appointment_id"]
        appt = state.appointments.get(appt_id)
        if appt is None:
            invalid.append(
                {"kind": kind, "appointment_id": appt_id, "reason_code": "APPOINTMENT_UNKNOWN"}
            )
            continue
        if appt["status"] != APPT_ACTIVE:
            invalid.append(
                {
                    "kind": kind,
                    "appointment_id": appt_id,
                    "reason_code": appt.get("reason_code") or "APPOINTMENT_INVALIDATED",
                    "detail": appt.get("reason_detail"),
                }
            )
            continue
        if kind == KIND_REVIEW:
            if appt_id not in state.review_scores:
                invalid.append(
                    {"kind": kind, "appointment_id": appt_id, "reason_code": "SCORE_MISSING"}
                )
        elif kind == KIND_ARBITRATION:
            arb = state.arbitrations.get(appt_id)
            if arb is None or arb.get("submission") is None:
                invalid.append(
                    {"kind": kind, "appointment_id": appt_id, "reason_code": "ARBITRATION_MISSING"}
                )
            else:
                for pair_appt_id in arb["pair_appointment_ids"]:
                    pair_appt = state.appointments.get(pair_appt_id)
                    if (
                        pair_appt is None
                        or pair_appt["status"] != APPT_ACTIVE
                        or pair_appt_id not in state.review_scores
                    ):
                        invalid.append(
                            {
                                "kind": "review-pair",
                                "appointment_id": pair_appt_id,
                                "reason_code": (
                                    pair_appt.get("reason_code")
                                    if pair_appt is not None
                                    else "APPOINTMENT_UNKNOWN"
                                )
                                or "PAIR_REVIEW_INVALID",
                            }
                        )
    return invalid


def publication_claimable(state: GradingState, pub: dict) -> bool:
    return not check_publication_basis(state, pub)


def grade_report(pub: dict, work: dict) -> dict:
    """构造作者可见的成绩报告：只含分项/总分与编号，绝不含评阅人身份。"""
    return {
        "schema": REPORT_SCHEMA,
        "publication_id": pub["publication_id"],
        "work_id": work["work_id"],
        "anon_code": work["anon_code"],
        "batch_id": pub["batch_id"],
        "published_at": pub["wall_at"],
        "items": [
            {
                "item_id": entry["item_id"],
                "label": entry.get("label", ""),
                "score": entry["score"],
                "max_score": entry["max_score"],
            }
            for entry in pub["item_scores"]
        ],
        "total": pub["total"],
    }
