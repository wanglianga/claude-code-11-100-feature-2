"""拼接制造（搭接短料 → 客户确认有接头 → 预留 → 领取 → 胶接固化 → 接头验收 → 发货）。

产品规则来自虚构客户确认，应用只做规则校验与证据留痕，不判断真实结构安全。

固定规则（服务端硬约束，前端不可改写）::

    每件净长 NET = 3000 mm
    最多一个搭接接头 (MAX_JOINTS = 1)
    搭接长度 LAP = 100 mm
    每段净长 ≥ MIN_SEGMENT = 600 mm
    构件 1400–1600 mm 为禁接区：接头覆盖区间不得与它相交
    连接件必须与构件材质一致；连接件数量 = 接头数
    胶接后固化 30 分钟，且接头验收通过才可发货

几何（两段时）：

    第 1 段占成品 [0, n1)
    第 2 段占成品 [n1 - LAP, n1 - LAP + n2)
    接头覆盖区间 = 两段重叠 = [n1 - LAP, n1)，宽度 LAP
    成品净长 = n1 + n2 - LAP 必须恰好等于 3000

例：n1=1900, n2=1200 → 3000，接头 [1800,1900)，避开 1400–1600 禁区。
    n1=1600, n2=1500 → 3000，接头 [1500,1600)，落入禁区 → 不得批准。

内部用料承诺协议（本实现同时支持，默认 approval_reserve）::

    approval_reserve : 方案获批即一次性预留全部短料与连接件，直到约定开工时刻；
                       逾期未领释放未领部分并通知重排。
    allot_on_pick    : 获批只保存方案不占料，在工装员领取时再同时锁定全部材料；
                       期间短料可能被别的订单先用，导致本单须重选物料后重新批准。

无论哪种协议，预留/领取都必须一次性锁定全部物料与连接件：任一不足则整体失败，
不留下半份有效工单。实际胶接后撤单只能进入成品处置，不把已用短料自动归还为未用库存。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..config import settings
from ..models import (
    AllocationState,
    Bar,
    BarStatus,
    JointAllocation,
    JointReport,
    Piece,
    PieceStatus,
    Requirement,
    ReworkTask,
    SpliceConnector,
    SpliceOrder,
    SpliceSegment,
    SpliceStatus,
    User,
)
from .common import DomainError, audit, next_code

NET_LENGTH = settings.splice_net_length_mm
MAX_JOINTS = settings.splice_max_joints
LAP = settings.splice_lap_mm
MIN_SEGMENT = settings.splice_min_segment_mm
FORBIDDEN_START = settings.splice_forbidden_start_mm
FORBIDDEN_END = settings.splice_forbidden_end_mm
CURE_MINUTES = settings.splice_cure_minutes

STRATEGY_LABELS = {"splice": "短料拼接路线", "whole_bar": "整根原材路线"}
POLICY_LABELS = {"approval_reserve": "获批即预留", "allot_on_pick": "临领时锁定"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _arrangement_valid(evaluation: dict) -> bool:
    """几何（净长/搭接/接头/禁区/段长）层面是否成立，忽略物料当下占用。"""
    codes = {i["code"] for i in evaluation["issues"]}
    material_blockers = {"stock_unavailable", "connector_shortage"}
    return not (codes - material_blockers)


def rules_dict() -> dict:
    return {
        "net_length_mm": NET_LENGTH,
        "max_joints": MAX_JOINTS,
        "lap_mm": LAP,
        "min_segment_mm": MIN_SEGMENT,
        "forbidden_zone": {"start_mm": FORBIDDEN_START, "end_mm": FORBIDDEN_END},
        "cure_minutes": CURE_MINUTES,
        "connector_matching": "连接件材质必须与构件材质一致",
        "note": "产品规则来自虚构客户确认；应用只校验与留痕，不判断真实结构安全",
    }


# --------------------------------------------------------------------------- geometry


def compute_geometry(segments: list[dict], *, net_length_mm: int = NET_LENGTH,
                     lap_mm: int = LAP, min_segment_mm: int = MIN_SEGMENT,
                     forbidden_start_mm: int = FORBIDDEN_START,
                     forbidden_end_mm: int = FORBIDDEN_END,
                     max_joints: int = MAX_JOINTS) -> dict:
    """给定有序段（每段含 net_length_mm, bar tag 等），计算成品几何与校验结论。"""
    issues: list[dict] = []
    segs = [dict(s) for s in segments]
    n = len(segs)
    if n < 2:
        issues.append({"code": "need_two_segments", "message": "拼接至少需要两段短料"})
    if n - 1 > max_joints:
        issues.append(
            {"code": "too_many_joints", "message": f"最多允许 {max_joints} 个接头，当前 {n - 1} 个"}
        )

    for i, s in enumerate(segs):
        net = int(s.get("net_length_mm", 0))
        if net < min_segment_mm:
            issues.append(
                {"code": "segment_too_short", "serial": i + 1,
                 "message": f"第 {i + 1} 段净长 {net}mm 少于下限 {min_segment_mm}mm"}
            )

    # 逐段布置在成品坐标系：每段相对成品起点顺次放置并按搭接回退覆盖，
    # 接头 = 相邻两段的重叠区间。
    # 第 i 段起点 = 成品净长累计（每段贡献 net_i - lap，第一段贡献 net_1）
    cursor = 0
    joints: list[dict] = []
    for i, s in enumerate(segs):
        net = int(s.get("net_length_mm", 0))
        start = cursor
        end = start + net
        s["finished_start_mm"] = start
        s["finished_end_mm"] = end
        s["lap_from_previous_mm"] = lap_mm if i > 0 else 0
        if i > 0:
            # 与上一段的重叠 = 本段起点 → 上一段终点
            j_start = start
            j_end = segs[i - 1]["finished_end_mm"]
            joints.append(
                {
                    "index": len(joints) + 1,
                    "between_segments": [i, i + 1],
                    "start_mm": j_start,
                    "end_mm": j_end,
                    "width_mm": j_end - j_start,
                    "in_forbidden_zone": (j_start < forbidden_end_mm and j_end > forbidden_start_mm),
                }
            )
        cursor = end - (lap_mm if i + 1 < n else 0)

    # 成品净长 = 各段净长之和 - 搭接 × 接头数
    net_total = sum(int(s.get("net_length_mm", 0)) for s in segs) - lap_mm * (n - 1 if n else 0)
    if net_total != net_length_mm:
        issues.append(
            {"code": "net_length_mismatch",
             "message": f"成品净长 {net_total}mm ≠ 客户要求 {net_length_mm}mm"
                        f"（段净长合计 {sum(int(s.get('net_length_mm', 0)) for s in segs)}mm - 搭接 {lap_mm}×{max(0, n - 1)}）"}
        )

    for j in joints:
        if j["in_forbidden_zone"]:
            issues.append(
                {"code": "joint_in_forbidden_zone",
                 "joint": j["index"],
                 "message": f"第 {j['index']} 个接头落在 {j['start_mm']}–{j['end_mm']}mm，"
                            f"与禁接区 {forbidden_start_mm}–{forbidden_end_mm}mm 相交，不得批准"}
            )
        if abs(j["width_mm"]) != lap_mm or j["width_mm"] <= 0:
            issues.append(
                {"code": "bad_lap", "joint": j["index"],
                 "message": f"第 {j['index']} 个接头覆盖 {j['width_mm']}mm，应为 {lap_mm}mm"}
            )

    return {
        "segments": [
            {
                "seq": i + 1,
                "bar_id": s.get("bar_id"),
                "tag": s.get("tag") or s.get("bar_tag") or "",
                "measured_length_mm": s.get("measured_length_mm"),
                "net_length_mm": int(s.get("net_length_mm", 0)),
                "trim_mm": (
                    max(0, int(s.get("measured_length_mm") or 0) - int(s.get("net_length_mm", 0)))
                    if s.get("measured_length_mm") is not None else 0
                ),
                "finished_start_mm": s["finished_start_mm"],
                "finished_end_mm": s["finished_end_mm"],
                "lap_from_previous_mm": s["lap_from_previous_mm"],
            }
            for i, s in enumerate(segs)
        ],
        "joints": joints,
        "joint_count": len(joints),
        "connector_count": len(joints),
        "net_length_mm": net_total,
        "target_net_length_mm": net_length_mm,
        "lap_mm": lap_mm,
        "valid": not issues,
        "issues": issues,
        "forbidden_zone": {"start_mm": forbidden_start_mm, "end_mm": forbidden_end_mm},
    }


def check_candidate_stock(segments: list[dict], material: str) -> list[dict]:
    """候选短料的静态检查（不查库存状态，只查“是否为已验收短料/长度是否够”）。"""
    problems = []
    for i, s in enumerate(segments):
        if not s.get("short_stock_accepted"):
            problems.append(
                {"code": "not_accepted_short_stock", "serial": i + 1,
                 "bar_tag": s.get("tag"),
                 "message": f"第 {i + 1} 段 {s.get('tag')} 不是已验收短料，不能进入拼接候选"}
            )
        measured = int(s.get("measured_length_mm") or 0)
        net = int(s.get("net_length_mm") or 0)
        if net > measured:
            problems.append(
                {"code": "segment_longer_than_stock", "serial": i + 1, "bar_tag": s.get("tag"),
                 "message": f"第 {i + 1} 段要求净长 {net}mm 超过短料实测 {measured}mm"}
            )
    return problems


# ----------------------------------------------------------------------- queries


async def _load_bar_for_segment(db: AsyncSession, bar_id: int) -> Bar:
    bar = await db.get(Bar, bar_id)
    if bar is None:
        raise DomainError(f"短料 #{bar_id} 不存在", code="not_found")
    return bar


async def list_accepted_short_stock(db: AsyncSession, material: str | None = None) -> list[Bar]:
    q = select(Bar).where(Bar.short_stock_accepted.is_(True)).order_by(Bar.measured_length_mm.desc(), Bar.tag)
    if material:
        q = q.where(Bar.material == material)
    return list((await db.scalars(q)).all())


async def list_connectors(db: AsyncSession) -> list[SpliceConnector]:
    return list((await db.scalars(select(SpliceConnector).order_by(SpliceConnector.material))).all())


async def find_connector(db: AsyncSession, material: str, *, lock: bool = False) -> SpliceConnector | None:
    q = select(SpliceConnector).where(SpliceConnector.material == material).order_by(SpliceConnector.id).limit(1)
    if lock:
        q = q.with_for_update()
    return await db.scalar(q)


async def _short_stock_candidates(db: AsyncSession, material: str, exclude_ids: set[int]) -> list[dict]:
    bars = await list_accepted_short_stock(db, material)
    return [
        {
            "bar_id": b.id,
            "tag": b.tag,
            "measured_length_mm": b.measured_length_mm,
            "status": b.status,
            "location": b.location,
        }
        for b in bars
        if b.id not in exclude_ids and b.status == BarStatus.AVAILABLE
    ]


def suggest_orders(candidates: list[dict], *, net_length: int = NET_LENGTH, lap: int = LAP,
                   min_segment: int = MIN_SEGMENT, forbidden_start: int = FORBIDDEN_START,
                   forbidden_end: int = FORBIDDEN_END) -> list[dict]:
    """从可用已验收短料里搜出能恰好构成 3000mm 且接头避开禁区的两段组合（有序）。"""
    out = []
    for a in candidates:
        for b in candidates:
            if a["bar_id"] == b["bar_id"]:
                continue
            n1, n2 = a["measured_length_mm"], b["measured_length_mm"]
            if n1 + n2 - lap != net_length:
                continue
            geom = compute_geometry(
                [
                    {"bar_id": a["bar_id"], "tag": a["tag"], "measured_length_mm": n1, "net_length_mm": n1},
                    {"bar_id": b["bar_id"], "tag": b["tag"], "measured_length_mm": n2, "net_length_mm": n2},
                ],
                net_length_mm=net_length, lap_mm=lap, min_segment_mm=min_segment,
                forbidden_start_mm=forbidden_start, forbidden_end_mm=forbidden_end,
            )
            if geom["valid"]:
                out.append(
                    {
                        "tags": [a["tag"], b["tag"]],
                        "net_lengths": [n1, n2],
                        "joint_mm": [geom["joints"][0]["start_mm"], geom["joints"][0]["end_mm"]],
                        "bar_ids": [a["bar_id"], b["bar_id"]],
                    }
                )
    return out[:8]


async def whole_bar_alternatives(db: AsyncSession, *, material: str, grade: str,
                                 allowed_grades: list[str]) -> list[dict]:
    """整根原材路线：不产生接头，直接占一根完整长材切出 3000mm。"""
    bars = list(
        (
            await db.scalars(
                select(Bar)
                .where(Bar.material == material)
                .where(Bar.short_stock_accepted.is_(False))
                .where(Bar.status == BarStatus.AVAILABLE)
                .where(Bar.measured_length_mm >= NET_LENGTH)
                .order_by(Bar.measured_length_mm, Bar.tag)
            )
        ).all()
    )
    out = []
    for b in bars:
        if b.grade not in allowed_grades:
            continue
        cuts_off = b.measured_length_mm - NET_LENGTH
        # 整材切出 3000mm 需一刀 + 5mm 锯缝；余下即尾部余料
        kerf = 5
        offcut = max(0, b.measured_length_mm - NET_LENGTH - kerf)
        out.append(
            {
                "bar_id": b.id,
                "tag": b.tag,
                "grade": b.grade,
                "measured_length_mm": b.measured_length_mm,
                "net_length_mm": NET_LENGTH,
                "kerf_mm": kerf,
                "offcut_mm": offcut,
                "offcut_meets_remnant_threshold": offcut >= settings.remnant_min_mm,
                "cure_minutes": 0,
                "joints": 0,
                "connectors": 0,
                "whole_bar_occupied_mm": b.measured_length_mm,
                "earliest_ship": "开切后即刻（无接头、无固化、无接头验收）",
                "evidence": "无拼接证据（整材路线不产生接头）",
                "note": f"占用完整长材 {b.measured_length_mm}mm；切出 {NET_LENGTH}mm 后余 {offcut}mm",
            }
        )
    return out


# ------------------------------------------------------------------ evaluation


async def evaluate(db: AsyncSession, *, requirement_id: int | None, segment_bar_ids: list[int],
                   segment_net_lengths: list[int] | None, material: str | None,
                   grade: str | None, allowed_grades: list[str] | None,
                   connector_material: str | None,
                   requirement_line_id: int | None = None) -> dict:
    """只读评估：实际短料 → 成品几何、接头与禁区、连接件、整材对照、最早发货。"""
    req = None
    line = None
    if requirement_id is not None:
        req = await db.get(Requirement, requirement_id, options=[selectinload(Requirement.lines)])
        if req is None:
            raise DomainError("需求不存在", code="not_found")
        material = material or req.material
        grade = grade or req.grade
        allowed_grades = allowed_grades or sorted({req.grade, *(req.substitutable_grades or [])})
        if requirement_line_id:
            line = next((x for x in req.lines if x.id == requirement_line_id), None)
    material = material or "Q235方钢"
    grade = grade or "A"
    allowed = sorted(set(allowed_grades or [grade]))

    line_length_warning = None
    if line is not None and line.length_mm != NET_LENGTH:
        line_length_warning = (
            f"关联需求定尺为 {line.length_mm}mm，而客户拼接规则为每件净长 {NET_LENGTH}mm，两者不一致"
        )

    bars = []
    for i, bid in enumerate(segment_bar_ids):
        bar = await _load_bar_for_segment(db, bid)
        net = (
            int(segment_net_lengths[i]) if segment_net_lengths and i < len(segment_net_lengths)
            else bar.measured_length_mm
        )
        bars.append(
            {
                "bar_id": bar.id,
                "tag": bar.tag,
                "material": bar.material,
                "grade": bar.grade,
                "measured_length_mm": bar.measured_length_mm,
                "status": bar.status,
                "short_stock_accepted": bool(bar.short_stock_accepted),
                "location": bar.location,
                "net_length_mm": net,
            }
        )

    seg_input = [
        {
            "bar_id": b["bar_id"], "tag": b["tag"], "measured_length_mm": b["measured_length_mm"],
            "net_length_mm": b["net_length_mm"], "short_stock_accepted": b["short_stock_accepted"],
        }
        for b in bars
    ]
    geometry = compute_geometry(seg_input)
    issues = list(geometry["issues"])
    if line_length_warning:
        issues.append({"code": "line_length_mismatch", "message": line_length_warning})
    issues += check_candidate_stock(seg_input, material)
    material_mismatch = [b["tag"] for b in bars if b["material"] != material]
    if material_mismatch:
        issues.append(
            {"code": "material_mismatch", "message": f"候选短料材质与构件不一致：{', '.join(material_mismatch)}"}
        )
    grade_mismatch = [b["tag"] for b in bars if b["grade"] not in allowed]
    if grade_mismatch:
        issues.append(
            {"code": "grade_not_allowed", "message": f"候选短料等级不在允许替代范围：{', '.join(grade_mismatch)}"}
        )
    busy = [b["tag"] for b in bars if b["status"] != BarStatus.AVAILABLE]
    if busy:
        issues.append(
            {"code": "stock_unavailable",
             "message": f"候选短料当前不可用（已锁定/加工中）：{', '.join(busy)}"}
        )

    # 连接件匹配与数量
    connector_count = geometry["connector_count"]
    connector = await find_connector(db, connector_material or material)
    connector_info = None
    if connector is not None:
        connector_info = {
            "code": connector.code,
            "material": connector.material,
            "name": connector.name,
            "available_qty": connector.available_qty,
            "reserved_qty": connector.reserved_qty,
            "consumed_qty": connector.consumed_qty,
        }
        if connector.material != material:
            issues.append(
                {"code": "connector_material_mismatch",
                 "message": f"连接件 {connector.code}（{connector.material}）与构件材质 {material} 不匹配"}
            )
        if connector.available_qty < connector_count:
            issues.append(
                {"code": "connector_shortage",
                 "message": f"连接件可用 {connector.available_qty} 个，需 {connector_count} 个"}
            )
    else:
        issues.append(
            {"code": "connector_missing", "message": f"没有匹配材质 {connector_material or material} 的连接件库存"}
        )

    # 反向排列复核（两段时交换段序，接头位置不同 —— 但 1600/1500 两种顺序都落在禁区）
    swap = None
    if len(seg_input) == 2:
        swapped = [dict(seg_input[1]), dict(seg_input[0])]
        swapped[0]["net_length_mm"] = int(swapped[0].get("net_length_mm", 0))
        swapped[1]["net_length_mm"] = int(swapped[1].get("net_length_mm", 0))
        sg = compute_geometry(swapped)
        swap = {
            "tags": [swapped[0]["tag"], swapped[1]["tag"]],
            "net_lengths": [swapped[0]["net_length_mm"], swapped[1]["net_length_mm"]],
            "valid": sg["valid"],
            "joint_mm": [sg["joints"][0]["start_mm"], sg["joints"][0]["end_mm"]] if sg["joints"] else None,
            "issues": sg["issues"],
        }

    candidates = await _short_stock_candidates(db, material, set(segment_bar_ids))
    suggestions = suggest_orders(candidates)

    whole = await whole_bar_alternatives(db, material=material, grade=grade, allowed_grades=allowed)
    whole = [w for w in whole if w["bar_id"] not in set(segment_bar_ids)]
    # 整材路线优先展示「切出 3000 后仍有余料」的完整长材（例题 4000→995），
    # 其次才退而求其次选用等长整材。
    with_offcut = [w for w in whole if w["offcut_mm"] > 0]
    best_whole = min(with_offcut or whole, key=lambda w: w["measured_length_mm"]) if whole else None

    splice_earliest = {
        "earliest_ship": f"胶接完成后固化 {CURE_MINUTES} 分钟并接头验收通过才可发货",
        "cure_minutes": CURE_MINUTES,
        "formula": "实际胶接时刻 + 30 分钟固化 + 接头验收通过",
        "estimate_before_glue": "以约定开工时刻计算：约定开工 + 30 分钟 + 验收",
    }

    valid = not issues and geometry["valid"]
    arrangement_valid = bool(geometry["valid"]) and not (
        {i["code"] for i in issues} - {"stock_unavailable", "connector_shortage"}
    )
    comparison = {
        "short_stock_route": {
            "strategy": "splice",
            "label": STRATEGY_LABELS["splice"],
            "feasible": arrangement_valid,
            "material_ready_now": valid,
            "net_length_mm": geometry["net_length_mm"],
            "joint_count": geometry["joint_count"],
            "connector_count": geometry["connector_count"],
            "short_stock_reused_mm": sum(b["net_length_mm"] for b in bars),
            "whole_long_bar_occupied_mm": 0,
            "cure_minutes": CURE_MINUTES,
            "earliest_ship": splice_earliest["earliest_ship"],
            "evidence": "拼接证据：段序、搭接覆盖、接头禁区复核、连接件匹配、固化计时、接头验收结论",
        },
        "whole_bar_route": {
            "strategy": "whole_bar",
            "label": STRATEGY_LABELS["whole_bar"],
            "feasible": best_whole is not None,
            "whole_long_bar_occupied_mm": best_whole["whole_bar_occupied_mm"] if best_whole else 0,
            "short_stock_reused_mm": 0,
            "joint_count": 0,
            "connector_count": 0,
            "cure_minutes": 0,
            "offcut_mm": best_whole["offcut_mm"] if best_whole else None,
            "earliest_ship": best_whole["earliest_ship"] if best_whole else "无完整长材，整材路线不可行",
            "evidence": best_whole["evidence"] if best_whole else "—",
            "best": best_whole,
        },
        "conclusion": (
            "整材路线交付直接、无接头与固化等待，但占用稀缺完整长材；"
            "拼接路线回用已验收短料，代价是连接件、30 分钟固化等待与接头验收。"
            "两条路线都满足同一客户 3000mm 尺寸与规则，请按完整长材占用与最早发货时点选择。"
        ),
    }

    return {
        "rules": rules_dict(),
        "material": material,
        "grade": grade,
        "allowed_grades": allowed,
        "connector_material": connector_material or material,
        "connector": connector_info,
        "segments": geometry["segments"],
        "joints": geometry["joints"],
        "joint_count": geometry["joint_count"],
        "connector_count": connector_count,
        "net_length_mm": geometry["net_length_mm"],
        "target_net_length_mm": NET_LENGTH,
        "valid": valid,
        "arrangement_valid": arrangement_valid,
        "issues": issues,
        "swap_check": swap,
        "suggestions": suggestions,
        "whole_bar_alternatives": whole[:5],
        "comparison": comparison,
        "splice_timing": splice_earliest,
        "requirement": (
            {"id": req.id, "code": req.code, "project": req.project} if req else None
        ),
        "line": (
            {"id": line.id, "length_mm": line.length_mm, "quantity": line.quantity} if line else None
        ),
    }


# ----------------------------------------------------------------------- orders


async def create_order(
    db: AsyncSession,
    *,
    requirement_id: int,
    requirement_line_id: int | None,
    segment_bar_ids: list[int],
    segment_net_lengths: list[int] | None,
    material: str | None,
    grade: str | None,
    allowed_grades: list[str] | None,
    connector_material: str | None,
    commitment_policy: str,
    planned_start_at: datetime | None,
    customer_accepted_joint_look: bool,
    customer_accept_note: str,
    user: User,
) -> SpliceOrder:
    if not customer_accepted_joint_look:
        raise DomainError(
            "客户尚未确认「有接头的外观」，不能生成拼接工单",
            code="customer_not_accepted",
            extra={"next_action": "先取得客户对有接头外观的书面确认，再生成拼接工单"},
        )
    if commitment_policy not in POLICY_LABELS:
        raise DomainError("未知的用料承诺协议", code="bad_commitment_policy")

    evaluation = await evaluate(
        db, requirement_id=requirement_id, segment_bar_ids=segment_bar_ids,
        segment_net_lengths=segment_net_lengths, material=material, grade=grade,
        allowed_grades=allowed_grades, connector_material=connector_material,
        requirement_line_id=requirement_line_id,
    )
    # 生成工单/改料只校验「产品规则 + 是否为已验收短料 + 连接件材质匹配」；
    # 短料当下是否被占用、连接件够不够，由预留/临领时的一次性锁定原子决定
    # （临领协议下方案可以先获批，领取时才发现被抢）。
    blocking_codes = {"stock_unavailable", "connector_shortage"}
    blocking = [i for i in evaluation["issues"] if i["code"] not in blocking_codes]
    if blocking or not _arrangement_valid(evaluation):
        raise DomainError(
            "该段序/短料组合不满足产品规则或物料条件，不能生成拼接工单",
            code="invalid_splice_arrangement",
            extra={"issues": evaluation["issues"], "joints": evaluation["joints"],
                   "swap_check": evaluation["swap_check"]},
        )

    req = await db.get(Requirement, requirement_id)
    if requirement_line_id and not any(l.id == requirement_line_id for l in req.lines):
        raise DomainError("需求明细行不存在", code="not_found")

    code = await next_code(db, SpliceOrder, "SPL")
    order = SpliceOrder(
        code=code,
        requirement_id=requirement_id,
        requirement_line_id=requirement_line_id,
        status=SpliceStatus.DRAFT,
        material=evaluation["material"],
        grade=evaluation["grade"],
        connector_material=evaluation["connector_material"],
        strategy="splice",
        planned_start_at=planned_start_at,
        commitment_policy=commitment_policy,
        customer_accepted_joint_look=True,
        customer_accept_note=customer_accept_note,
        customer_accept_at=_now(),
        computed={
            "net_length_mm": evaluation["net_length_mm"],
            "joint_count": evaluation["joint_count"],
            "connector_count": evaluation["connector_count"],
            "joints": evaluation["joints"],
            "segments": evaluation["segments"],
            "comparison": evaluation["comparison"],
            "suggestions": evaluation["suggestions"],
        },
        whole_bar_source=evaluation["comparison"]["whole_bar_route"].get("best") or {},
        created_by=user.id,
    )
    db.add(order)
    await db.flush()
    for i, s in enumerate(evaluation["segments"]):
        db.add(
            SpliceSegment(
                order_id=order.id,
                seq=i + 1,
                bar_id=s["bar_id"],
                net_length_mm=s["net_length_mm"],
                finished_start_mm=s["finished_start_mm"],
                finished_end_mm=s["finished_end_mm"],
                lap_from_previous_mm=s["lap_from_previous_mm"],
                joint_start_mm=(evaluation["joints"][i]["start_mm"] if i < len(evaluation["joints"]) else None),
                joint_end_mm=(evaluation["joints"][i]["end_mm"] if i < len(evaluation["joints"]) else None),
            )
        )
    await audit(db, actor=user, action="splice.create", entity="splice_order", entity_id=order.id,
                payload={"segments": [s["tag"] for s in evaluation["segments"]],
                         "joints": evaluation["joints"], "policy": commitment_policy})
    await db.flush()
    return order


async def revise_order(
    db: AsyncSession,
    order_id: int,
    *,
    segment_bar_ids: list[int],
    segment_net_lengths: list[int] | None,
    connector_material: str | None,
    customer_accepted_joint_look: bool,
    customer_accept_note: str,
    user: User,
) -> SpliceOrder:
    """获批/草稿阶段的候选失效后重选物料并复核（不触碰已胶成品）。"""
    order = await db.get(SpliceOrder, order_id)
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.status not in (SpliceStatus.DRAFT, SpliceStatus.APPROVED):
        raise DomainError(
            f"工单状态为 {order.status}，已预留/已领/已胶接的工单不能改物料；"
            "如需换料须先释放未领预留或走成品处置",
            code="bad_status",
        )
    if not customer_accepted_joint_look:
        raise DomainError("改料后仍需保留客户「有接头外观」的确认", code="customer_not_accepted")

    evaluation = await evaluate(
        db, requirement_id=order.requirement_id, segment_bar_ids=segment_bar_ids,
        segment_net_lengths=segment_net_lengths, material=order.material, grade=order.grade,
        allowed_grades=[order.grade], connector_material=connector_material or order.connector_material,
        requirement_line_id=order.requirement_line_id,
    )
    if not evaluation["arrangement_valid"]:
        raise DomainError(
            "新段序/短料组合仍不满足产品规则，复核未通过",
            code="invalid_splice_arrangement",
            extra={"issues": evaluation["issues"], "swap_check": evaluation["swap_check"]},
        )

    # 清掉旧段序（此时没有任何活动预留）
    for seg in list(order.segments):
        await db.delete(seg)
    await db.flush()
    order.computed = {
        "net_length_mm": evaluation["net_length_mm"],
        "joint_count": evaluation["joint_count"],
        "connector_count": evaluation["connector_count"],
        "joints": evaluation["joints"],
        "segments": evaluation["segments"],
        "comparison": evaluation["comparison"],
        "suggestions": evaluation["suggestions"],
    }
    order.connector_material = evaluation["connector_material"]
    order.whole_bar_source = evaluation["comparison"]["whole_bar_route"].get("best") or {}
    order.customer_accept_note = customer_accept_note
    order.customer_accept_at = _now()
    for i, s in enumerate(evaluation["segments"]):
        db.add(
            SpliceSegment(
                order_id=order.id, seq=i + 1, bar_id=s["bar_id"], net_length_mm=s["net_length_mm"],
                finished_start_mm=s["finished_start_mm"], finished_end_mm=s["finished_end_mm"],
                lap_from_previous_mm=s["lap_from_previous_mm"],
                joint_start_mm=(evaluation["joints"][i]["start_mm"] if i < len(evaluation["joints"]) else None),
                joint_end_mm=(evaluation["joints"][i]["end_mm"] if i < len(evaluation["joints"]) else None),
            )
        )
    await audit(db, actor=user, action="splice.revise", entity="splice_order", entity_id=order.id,
                payload={"segments": [s["tag"] for s in evaluation["segments"]]})
    await db.flush()
    return order


async def _active_allocations_for_bar(db: AsyncSession, bar_id: int) -> list[JointAllocation]:
    return list(
        (
            await db.scalars(
                select(JointAllocation)
                .where(JointAllocation.bar_id == bar_id,
                       JointAllocation.kind == "short_bar",
                       JointAllocation.state.in_([AllocationState.RESERVED, AllocationState.PICKED]))
            )
        ).all()
    )


async def _reserve_all(db: AsyncSession, order: SpliceOrder, user: User, *,
                       mark_picked: bool) -> dict:
    """一次性锁定全部短料与连接件。任一不足 → 整体失败，不留半份有效工单。"""
    if not order.segments:
        raise DomainError("工单没有段序", code="no_segments")

    bar_ids = sorted({s.bar_id for s in order.segments})
    locked = (
        await db.scalars(select(Bar).where(Bar.id.in_(bar_ids)).order_by(Bar.id).with_for_update())
    ).all()
    by_id = {b.id: b for b in locked}
    conflicts = []
    for seg in order.segments:
        bar = by_id.get(seg.bar_id)
        if bar is None:
            conflicts.append({"bar_id": seg.bar_id, "reason": "短料不存在"})
            continue
        if bar.material != order.material:
            conflicts.append({"tag": bar.tag, "reason": "材质不匹配"})
        if not bar.short_stock_accepted:
            conflicts.append({"tag": bar.tag, "reason": "不是已验收短料"})
        if bar.measured_length_mm < seg.net_length_mm:
            conflicts.append({"tag": bar.tag, "reason": f"实测 {bar.measured_length_mm}mm 短于段净长 {seg.net_length_mm}mm"})
        if bar.status != BarStatus.AVAILABLE:
            holder = await _active_allocations_for_bar(db, bar.id)
            conflicts.append(
                {"tag": bar.tag, "status": bar.status,
                 "held_by_splice_order": holder[0].order_id if holder else None,
                 "reason": "已被其他订单预留/领取或已加工"}
            )

    connector = await find_connector(db, order.connector_material, lock=True)
    joints = max(0, len(order.segments) - 1)
    if connector is None:
        conflicts.append({"connector_material": order.connector_material, "reason": "无匹配连接件库存"})
    elif connector.material != order.material:
        conflicts.append({"connector": connector.code, "reason": "连接件材质与构件不匹配"})
    elif connector.available_qty < joints:
        conflicts.append(
            {"connector": connector.code, "reason": f"连接件可用 {connector.available_qty} 个，需 {joints} 个"}
        )

    if conflicts:
        # 尚未改动任何行；抛错由上层回滚，绝不留下半份有效工单。
        raise DomainError(
            "不能同时锁定全部短料与连接件，本单未创建任何有效预留",
            code="material_unavailable",
            extra={"conflicts": conflicts,
                   "next_action": "更换可用已验收短料/补充连接件后重选物料并重新批准"},
        )

    now = _now()
    for seg in order.segments:
        bar = by_id[seg.bar_id]
        bar.status = BarStatus.RESERVED
        alloc = JointAllocation(
            order_id=order.id, kind="short_bar", bar_id=bar.id, quantity=1,
            state=AllocationState.RESERVED, reserved_at=now,
            note=f"第 {seg.seq} 段净长 {seg.net_length_mm}mm"
                 + (f"（裁短 {bar.measured_length_mm - seg.net_length_mm}mm）"
                    if bar.measured_length_mm > seg.net_length_mm else ""),
        )
        if mark_picked:
            alloc.state = AllocationState.PICKED
            alloc.picked_at = now
            seg.note = (seg.note + " | 已由工装员领取").strip(" |")
        db.add(alloc)
    if joints:
        connector.reserved_qty += joints
        db.add(
            JointAllocation(
                order_id=order.id, kind="connector", connector_id=connector.id, quantity=joints,
                state=AllocationState.PICKED if mark_picked else AllocationState.RESERVED,
                reserved_at=now, picked_at=now if mark_picked else None,
                note=f"{connector.material} 连接件 × {joints}",
            )
        )
    for seg in order.segments:
        if joints and seg.seq <= joints:
            seg.connector_serial = f"{connector.code}#{seg.seq:02d}"

    order.reserved_at = now
    order.picked_at = now if mark_picked else None
    order.status = SpliceStatus.PICKED if mark_picked else SpliceStatus.RESERVED
    order.commit_deadline_at = _as_aware(order.planned_start_at)
    await audit(db, actor=user, action="splice.reserve" if not mark_picked else "splice.pick",
                entity="splice_order", entity_id=order.id,
                payload={"bars": [s.bar.tag for s in order.segments], "connector": connector.code,
                         "joints": joints, "policy": order.commitment_policy})
    await db.flush()
    return {
        "bars": [by_id[s.bar_id].tag for s in order.segments],
        "connector": connector.code,
        "joints": joints,
        "reserved_at": now.isoformat(),
        "deadline": order.commit_deadline_at.isoformat() if order.commit_deadline_at else None,
    }


async def approve_order(db: AsyncSession, order_id: int, user: User) -> dict:
    order = await db.get(
        SpliceOrder, order_id,
        options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
                 selectinload(SpliceOrder.requirement).selectinload(Requirement.lines)],
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.status == SpliceStatus.APPROVED:
        # 幂等批准；若为获批即预留协议且尚未预留则补预留
        if order.commitment_policy == "approval_reserve" and order.reserved_at is None:
            await _reserve_all(db, order, user, mark_picked=False)
        return {"order": order, "status": order.status, "already": True}
    if order.status not in (SpliceStatus.DRAFT,):
        raise DomainError(f"工单状态 {order.status} 不可批准", code="bad_status")
    if not order.customer_accepted_joint_look:
        raise DomainError("客户未确认有接头外观，不能批准", code="customer_not_accepted")

    # 复核几何：段序可能在创建后被篡改
    segs = [
        {"bar_id": s.bar_id, "tag": s.bar.tag, "measured_length_mm": s.bar.measured_length_mm,
         "net_length_mm": s.net_length_mm}
        for s in order.segments
    ]
    geom = compute_geometry(segs)
    if not geom["valid"]:
        raise DomainError("段序复核未通过，不能批准", code="invalid_splice_arrangement",
                          extra={"issues": geom["issues"]})

    order.status = SpliceStatus.APPROVED
    order.approved_at = _now()
    order.approved_by = user.id
    await audit(db, actor=user, action="splice.approve", entity="splice_order", entity_id=order.id,
                payload={"joints": geom["joints"], "policy": order.commitment_policy})
    await db.flush()

    if order.commitment_policy == "approval_reserve":
        reservation = await _reserve_all(db, order, user, mark_picked=False)
    else:
        reservation = None
    return {"order": order, "status": order.status, "already": False, "reservation": reservation}


async def reserve_order(db: AsyncSession, order_id: int, user: User) -> dict:
    """显式预留（获批即预留协议下可重试/补充；临领协议下不改变策略）。"""
    order = await db.get(SpliceOrder, order_id,
                         options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar)])
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.commitment_policy != "approval_reserve":
        raise DomainError(
            "该单采用「临领时锁定」协议：获批后不占料，须在领取时同时锁定全部材料",
            code="policy_mismatch",
        )
    if order.status == SpliceStatus.RESERVED:
        raise DomainError("已预留，请勿重复预留", code="already_reserved")
    if order.status != SpliceStatus.APPROVED:
        raise DomainError(f"工单状态 {order.status} 不可预留", code="bad_status")
    if order.commit_deadline_at and _now() > order.commit_deadline_at:
        raise DomainError("已超过约定开工时刻，不能再预留", code="deadline_passed")
    return await _reserve_all(db, order, user, mark_picked=False)


async def pick_order(db: AsyncSession, order_id: int, user: User) -> dict:
    """工装员领取。临领协议下在此刻才一次性锁定全部材料。"""
    order = await db.get(SpliceOrder, order_id,
                         options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar)])
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")

    if order.status == SpliceStatus.PICKED:
        raise DomainError("已领取，请勿重复领取", code="already_picked")
    if order.status == SpliceStatus.RESERVED:
        # 领取前复核：预留的短料仍在、未被挪作他用
        for seg in order.segments:
            bar = seg.bar
            if bar.status != BarStatus.RESERVED:
                raise DomainError(
                    f"短料 {bar.tag} 状态 {bar.status}，预留已失效，须重新取料并复核",
                    code="reservation_invalid",
                )
        now = _now()
        allocs = [a for a in order.allocations if a.state == AllocationState.RESERVED]
        for a in allocs:
            a.state = AllocationState.PICKED
            a.picked_at = now
        order.status = SpliceStatus.PICKED
        order.picked_at = now
        for seg in order.segments:
            seg.note = (seg.note + " | 已由工装员领取").strip(" |")
        await audit(db, actor=user, action="splice.pick", entity="splice_order", entity_id=order.id,
                    payload={"policy": order.commitment_policy})
        await db.flush()
        return {"mode": "from_reservation", "bars": [s.bar.tag for s in order.segments], "picked_at": now.isoformat()}

    if order.status == SpliceStatus.APPROVED:
        if order.commitment_policy != "allot_on_pick":
            raise DomainError("获批即预留协议下，工单应先预留再领取", code="not_reserved")
        # 临领时锁定：一次锁定全部材料后再领取
        reservation = await _reserve_all(db, order, user, mark_picked=True)
        return {"mode": "allot_on_pick", **reservation}

    raise DomainError(f"工单状态 {order.status} 不可领取", code="bad_status")


async def glue_order(db: AsyncSession, order_id: int, *, idempotency_key: str, note: str,
                     user: User) -> dict:
    order = await db.get(SpliceOrder, order_id,
                         options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar)])
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    key = idempotency_key.strip()
    if not key:
        raise DomainError("必须提供幂等键（胶接报工单号），防止重复胶接报工", code="missing_idempotency_key")

    prior = await db.scalar(
        select(JointReport).where(JointReport.order_id == order.id, JointReport.kind == "glue",
                                  JointReport.idempotency_key == key)
    )
    if prior is not None:
        return {"duplicate": True, "message": "该胶接报工单号已处理，返回首次结果，不重复扣料",
                "order_id": order.id, "glued_at": order.glued_at.isoformat() if order.glued_at else None}

    if order.status == SpliceStatus.GLUED or order.status in (
        SpliceStatus.INSPECTION_PASSED, SpliceStatus.INSPECTION_FAILED, SpliceStatus.SHIPPED
    ):
        raise DomainError(
            "工单已胶接，不能重复胶接报工（同一短料不能重复胶接）",
            code="already_glued",
            extra={"glued_at": order.glued_at.isoformat() if order.glued_at else None},
        )
    if order.status != SpliceStatus.PICKED:
        raise DomainError(
            f"工单状态 {order.status} 不能胶接：必须先一次性锁定并领取全部物料与连接件",
            code="not_picked",
        )

    now = _now()
    cure_minutes = settings.splice_cure_minutes
    cure_done = now + timedelta(minutes=cure_minutes)
    order.status = SpliceStatus.GLUED
    order.glued_at = now
    order.cure_minutes = cure_minutes
    order.cure_done_at = cure_done
    order.inspection_note = note

    for a in order.allocations:
        if a.state == AllocationState.PICKED:
            a.state = AllocationState.CONSUMED
            a.consumed_at = now
    for seg in order.segments:
        bar = seg.bar
        bar.status = BarStatus.CONSUMED
    connector = await find_connector(db, order.connector_material, lock=True)
    if connector is not None:
        joints = max(0, len(order.segments) - 1)
        connector.reserved_qty = max(0, connector.reserved_qty - joints)
        connector.consumed_qty += joints

    db.add(JointReport(order_id=order.id, kind="glue", idempotency_key=key, note=note, created_by=user.id))
    order.evidence = {
        **(order.evidence or {}),
        "glue": {
            "glued_at": now.isoformat(),
            "cure_minutes": cure_minutes,
            "cure_done_at": cure_done.isoformat(),
            "idempotency_key": key,
        },
    }
    await audit(db, actor=user, action="splice.glue", entity="splice_order", entity_id=order.id,
                payload={"idempotency_key": key, "cure_done_at": cure_done.isoformat()})
    await db.flush()
    return {
        "duplicate": False,
        "order_id": order.id,
        "glued_at": now.isoformat(),
        "cure_minutes": cure_minutes,
        "cure_done_at": cure_done.isoformat(),
        "status": order.status,
        "note": f"胶接完成，固化 {cure_minutes} 分钟；固化完成并接头验收通过后才可发货",
    }


async def inspect_order(db: AsyncSession, order_id: int, *, passed: bool, idempotency_key: str,
                        note: str, user: User) -> dict:
    order = await db.get(
        SpliceOrder, order_id,
        options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
                 selectinload(SpliceOrder.requirement)],
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    key = idempotency_key.strip()
    if not key:
        raise DomainError("必须提供幂等键（接头验收单号）", code="missing_idempotency_key")
    prior = await db.scalar(
        select(JointReport).where(JointReport.order_id == order.id, JointReport.kind == "inspection",
                                  JointReport.idempotency_key == key)
    )
    if prior is not None:
        return {"duplicate": True, "message": "该接头验收单号已处理，返回首次结果",
                "passed": prior.passed, "status": order.status}

    if order.status == SpliceStatus.INSPECTION_PASSED:
        raise DomainError("接头已验收通过，请勿重复验收", code="already_inspected")
    if order.status == SpliceStatus.INSPECTION_FAILED:
        raise DomainError("接头已验收失败，不能重复验收通过；该成品只能进入成品处置/补做",
                          code="already_failed",
                          extra={"disposition": order.disposition or "成品处置"})
    if order.status != SpliceStatus.GLUED:
        raise DomainError(f"工单状态 {order.status} 不能验收：必须先胶接", code="not_glued")
    if order.cure_done_at is None:
        raise DomainError("缺少固化计时，不能验收", code="no_cure_timer")

    now = _now()
    cure_done = _as_aware(order.cure_done_at)
    if now < cure_done:
        remaining = int((cure_done - now).total_seconds())
        raise DomainError(
            "仍在固化中，固化未满 30 分钟不得验收/发货",
            code="cure_not_done",
            extra={"remaining_seconds": remaining, "cure_done_at": cure_done.isoformat(),
                   "next_action": f"还需固化 {remaining} 秒（约 {-(-remaining // 60)} 分钟）"},
        )

    order.inspected_at = now
    order.inspection_note = note
    db.add(JointReport(order_id=order.id, kind="inspection", idempotency_key=key, passed=passed,
                       note=note, created_by=user.id))

    if passed:
        order.status = SpliceStatus.INSPECTION_PASSED
        # 验收通过才生成可签收成品；此时才计入“已切出”，此前需求一直显示缺件
        piece = Piece(
            code=await next_code(db, Piece, "SPL-PC"),
            requirement_id=order.requirement_id,
            plan_id=None,
            plan_bar_id=None,
            bar_id=None,
            grade=order.grade,
            length_mm=order.computed.get("net_length_mm", NET_LENGTH),
            cut_no=None,
            status=PieceStatus.CUT,
            cut_at=order.glued_at,
            note=f"拼接成品：工单 {order.code}，接头 {max(0, len(order.segments) - 1)} 个，固化验收通过",
        )
        db.add(piece)
        await db.flush()
        order.piece_id = piece.id
        order.evidence = {
            **(order.evidence or {}),
            "inspection": {"passed": True, "inspected_at": now.isoformat(), "note": note},
            "piece": {"id": piece.id, "code": piece.code},
        }
        await audit(db, actor=user, action="splice.inspect_pass", entity="splice_order", entity_id=order.id,
                    payload={"piece": piece.code})
        await db.flush()
        return {
            "duplicate": False,
            "passed": True,
            "status": order.status,
            "piece": {"id": piece.id, "code": piece.code, "length_mm": piece.length_mm, "status": piece.status},
            "next_action": "成品可回查全部来源，可安排发货；项目仍按实际成品签收",
        }

    order.status = SpliceStatus.INSPECTION_FAILED
    order.disposition = "成品处置（不得自动归还为未用短料）"
    order.evidence = {
        **(order.evidence or {}),
        "inspection": {"passed": False, "inspected_at": now.isoformat(), "note": note},
    }
    # 质量结论 + 订单缺件：生成补做任务，需求进度继续显示缺件
    db.add(
        ReworkTask(
            requirement_id=order.requirement_id,
            piece_id=None,
            missing_length_mm=order.computed.get("net_length_mm", NET_LENGTH),
            grade=order.grade,
            quantity=1,
            reason="splice_inspect_fail",
            detail=f"拼接工单 {order.code} 接头验收失败：{note or '接头不合格'}；成品进入处置，短料不归还",
        )
    )
    await audit(db, actor=user, action="splice.inspect_fail", entity="splice_order", entity_id=order.id,
                payload={"note": note})
    await db.flush()
    return {
        "duplicate": False,
        "passed": False,
        "status": order.status,
        "disposition": order.disposition,
        "next_action": "成品进入处置；订单仍缺件，需补做或重新取料拼接后再验收",
    }


async def ship_order(db: AsyncSession, order_id: int, *, user: User, note: str = "") -> dict:
    order = await db.get(
        SpliceOrder, order_id,
        options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
                 selectinload(SpliceOrder.allocations)],
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.status == SpliceStatus.SHIPPED:
        raise DomainError("已发货", code="already_shipped")
    if order.status != SpliceStatus.INSPECTION_PASSED:
        extra = {}
        if order.status == SpliceStatus.GLUED and order.cure_done_at:
            now = _now()
            cure_done = _as_aware(order.cure_done_at)
            if now < cure_done:
                extra = {"remaining_seconds": int((cure_done - now).total_seconds()),
                         "cure_done_at": cure_done.isoformat(),
                         "next_action": "固化未满 30 分钟，抢发货被拒绝；固化完成并通过接头验收后才能发货"}
        raise DomainError(
            "未通过固化+接头验收，不能发货",
            code="cure_not_done" if extra else "not_inspected",
            extra=extra or {"next_action": "先完成胶接 → 固化 30 分钟 → 接头验收通过"},
        )
    now = _now()
    order.status = SpliceStatus.SHIPPED
    order.disposition = order.disposition or "已发货"
    order.evidence = {
        **(order.evidence or {}),
        "shipped": {"at": now.isoformat(), "note": note, "piece_id": order.piece_id},
    }
    await audit(db, actor=user, action="splice.ship", entity="splice_order", entity_id=order.id,
                payload={"piece_id": order.piece_id, "note": note})
    await db.flush()
    return {"status": order.status, "shipped_at": now.isoformat(), "piece_id": order.piece_id}


async def cancel_order(db: AsyncSession, order_id: int, *, reason: str, user: User) -> dict:
    order = await db.get(
        SpliceOrder, order_id,
        options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
                 selectinload(SpliceOrder.allocations).selectinload(JointAllocation.connector)],
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.status == SpliceStatus.CANCELLED:
        raise DomainError("已取消", code="already_cancelled")

    now = _now()
    consumed = any(a.state == AllocationState.CONSUMED for a in order.allocations)
    glued = order.glued_at is not None or consumed
    released_bars, released_connectors = [], 0
    if not glued:
        # 未实际胶接：未领取/未耗用的短料与连接件可释放
        for a in order.allocations:
            if a.state in (AllocationState.RESERVED, AllocationState.PICKED):
                if a.kind == "short_bar" and a.bar is not None:
                    a.bar.status = BarStatus.AVAILABLE
                    released_bars.append(a.bar.tag)
                if a.kind == "connector" and a.connector is not None:
                    a.connector.reserved_qty = max(0, a.connector.reserved_qty - a.quantity)
                    released_connectors += a.quantity
                a.state = AllocationState.RELEASED
                a.released_at = now
        order.disposition = "胶接前撤单：未领/未胶材料已释放"
    else:
        # 实际胶接后撤单：只能进入成品处置，短料不自动归还
        for a in order.allocations:
            if a.kind == "short_bar" and a.bar is not None:
                a.bar.status = BarStatus.CONSUMED
        order.disposition = "成品处置：已胶接，短料与连接件已实际耗用，不得自动归还为未用库存"

    order.status = SpliceStatus.CANCELLED
    order.evidence = {
        **(order.evidence or {}),
        "cancel": {"reason": reason, "at": now.isoformat(),
                   "released_bars": released_bars, "glued": glued,
                   "disposition": order.disposition},
    }
    await audit(db, actor=user, action="splice.cancel", entity="splice_order", entity_id=order.id,
                payload={"reason": reason, "glued": glued, "released_bars": released_bars})
    await db.flush()
    return {
        "status": order.status,
        "released_bars": released_bars,
        "released_connectors": released_connectors,
        "disposition": order.disposition,
        "note": ("未胶接：未领材料已释放回可用库存" if not glued
                 else "已胶接：仅进入成品处置，不把已用短料自动归还为未用库存"),
    }


def _minutes_left(order: SpliceOrder) -> int:
    if not order.cure_done_at:
        return 0
    now = _now()
    done = _as_aware(order.cure_done_at)
    return max(0, int((done - now).total_seconds() // 60) + 1)


async def expire_order(db: AsyncSession, order_id: int, *, reason: str, user: User,
                       force: bool = False) -> dict:
    """预留逾期：释放未领部分并通知重排。已胶接的成品不受影响。"""
    order = await db.get(
        SpliceOrder, order_id,
        options=[selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
                 selectinload(SpliceOrder.allocations).selectinload(JointAllocation.connector)],
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.glued_at is not None:
        raise DomainError(
            "该工单已实际胶接，候选失效不等于撤销已胶成品，不能按逾期释放",
            code="already_glued",
            extra={"disposition": order.disposition or "成品处置"},
        )
    if order.status not in (SpliceStatus.RESERVED, SpliceStatus.APPROVED):
        raise DomainError(f"工单状态 {order.status} 不可逾期释放", code="bad_status")
    deadline = _as_aware(order.commit_deadline_at or order.planned_start_at)
    if not force and deadline is not None and _now() <= deadline:
        raise DomainError("尚未到约定开工时刻，不能按逾期释放",
                          code="deadline_not_reached",
                          extra={"deadline": deadline.isoformat()})

    now = _now()
    released = []
    if order.status == SpliceStatus.RESERVED:
        for a in order.allocations:
            if a.state == AllocationState.RESERVED:
                if a.kind == "short_bar" and a.bar is not None:
                    a.bar.status = BarStatus.AVAILABLE
                    released.append(a.bar.tag)
                if a.kind == "connector" and a.connector is not None:
                    a.connector.reserved_qty = max(0, a.connector.reserved_qty - a.quantity)
                a.state = AllocationState.RELEASED
                a.released_at = now
    order.status = SpliceStatus.EXPIRED
    order.disposition = "预留逾期：已释放未领部分并通知重排"
    order.evidence = {
        **(order.evidence or {}),
        "expire": {"reason": reason, "at": now.isoformat(), "released_bars": released},
    }
    db.add(
        ReworkTask(
            requirement_id=order.requirement_id,
            piece_id=None,
            missing_length_mm=order.computed.get("net_length_mm", NET_LENGTH),
            grade=order.grade,
            quantity=1,
            reason="splice_reschedule",
            detail=f"拼接工单 {order.code} 预留逾期（{reason}）：已释放未领短料 {', '.join(released) or '无'}，需重新选料并批准",
        )
    )
    await audit(db, actor=user, action="splice.expire", entity="splice_order", entity_id=order.id,
                payload={"reason": reason, "released_bars": released})
    await db.flush()
    return {"status": order.status, "released_bars": released,
            "notice": "已释放未领部分并生成重排任务；已存在的已胶成品不会被撤销"}


# --------------------------------------------------------------------- serialise


def order_public_dict(order: SpliceOrder, *, now: datetime | None = None) -> dict:
    now = now or _now()
    segs = []
    for s in sorted(order.segments, key=lambda x: x.seq):
        segs.append(
            {
                "seq": s.seq,
                "bar_id": s.bar_id,
                "tag": s.bar.tag if s.bar else None,
                "measured_length_mm": s.bar.measured_length_mm if s.bar else None,
                "material": s.bar.material if s.bar else None,
                "grade": s.bar.grade if s.bar else None,
                "net_length_mm": s.net_length_mm,
                "trim_mm": max(0, (s.bar.measured_length_mm - s.net_length_mm) if s.bar else 0),
                "finished_start_mm": s.finished_start_mm,
                "finished_end_mm": s.finished_end_mm,
                "lap_from_previous_mm": s.lap_from_previous_mm,
                "joint_start_mm": s.joint_start_mm,
                "joint_end_mm": s.joint_end_mm,
                "connector_serial": s.connector_serial,
                "note": s.note,
                "bar_status": s.bar.status if s.bar else None,
            }
        )
    joints = []
    for s in sorted(order.segments, key=lambda x: x.seq):
        if s.joint_start_mm is not None and s.joint_end_mm is not None:
            joints.append(
                {
                    "index": s.seq,
                    "start_mm": s.joint_start_mm,
                    "end_mm": s.joint_end_mm,
                    "width_mm": s.joint_end_mm - s.joint_start_mm,
                    "in_forbidden_zone": (s.joint_start_mm < FORBIDDEN_END and s.joint_end_mm > FORBIDDEN_START),
                    "connector_serial": s.connector_serial,
                }
            )
    allocations = []
    for a in order.allocations:
        allocations.append(
            {
                "id": a.id,
                "kind": a.kind,
                "bar_id": a.bar_id,
                "bar_tag": a.bar.tag if a.bar else None,
                "connector_id": a.connector_id,
                "connector_code": a.connector.code if a.connector else None,
                "quantity": a.quantity,
                "state": a.state,
                "reserved_at": a.reserved_at.isoformat() if a.reserved_at else None,
                "picked_at": a.picked_at.isoformat() if a.picked_at else None,
                "consumed_at": a.consumed_at.isoformat() if a.consumed_at else None,
                "released_at": a.released_at.isoformat() if a.released_at else None,
                "note": a.note,
            }
        )

    cure_remaining_sec = 0
    if order.cure_done_at and order.status == SpliceStatus.GLUED:
        cure_remaining_sec = max(0, int((_as_aware(order.cure_done_at) - now).total_seconds()))

    lifecycle = {
        "approved": bool(order.approved_at),
        "reserved": order.reserved_at is not None,
        "picked": order.picked_at is not None,
        "glued": order.glued_at is not None,
        "cure_done": bool(order.cure_done_at and now >= _as_aware(order.cure_done_at)),
        "inspection_passed": order.status == SpliceStatus.INSPECTION_PASSED,
        "inspection_failed": order.status == SpliceStatus.INSPECTION_FAILED,
        "shipped": order.status == SpliceStatus.SHIPPED,
        "expired": order.status == SpliceStatus.EXPIRED,
    }

    return {
        "id": order.id,
        "code": order.code,
        "status": order.status,
        "status_label": {
            "draft": "草稿", "approved": "已批准", "reserved": "已预留", "picked": "已领取",
            "glued": "胶接固化中", "inspection_passed": "接头验收通过", "inspection_failed": "接头验收失败",
            "shipped": "已发货", "expired": "预留逾期", "cancelled": "已取消",
        }.get(order.status, order.status),
        "strategy": order.strategy,
        "strategy_label": STRATEGY_LABELS.get(order.strategy, order.strategy),
        "requirement": {
            "id": order.requirement.id, "code": order.requirement.code,
            "project": order.requirement.project,
        } if order.requirement else None,
        "requirement_line_id": order.requirement_line_id,
        "material": order.material,
        "grade": order.grade,
        "connector_material": order.connector_material,
        "rules": rules_dict(),
        "net_length_mm": order.computed.get("net_length_mm"),
        "target_net_length_mm": NET_LENGTH,
        "joint_count": order.computed.get("joint_count"),
        "connector_count": order.computed.get("connector_count"),
        "joints": joints,
        "forbidden_zone": {"start_mm": FORBIDDEN_START, "end_mm": FORBIDDEN_END},
        "segments": segs,
        "allocations": allocations,
        "computed": order.computed,
        "evidence": order.evidence,
        "whole_bar_source": order.whole_bar_source,
        "customer": {
            "accepted_joint_look": bool(order.customer_accepted_joint_look),
            "note": order.customer_accept_note,
            "accepted_at": order.customer_accept_at.isoformat() if order.customer_accept_at else None,
        },
        "commitment": {
            "policy": order.commitment_policy,
            "policy_label": POLICY_LABELS.get(order.commitment_policy, order.commitment_policy),
            "planned_start_at": order.planned_start_at.isoformat() if order.planned_start_at else None,
            "commit_deadline_at": order.commit_deadline_at.isoformat() if order.commit_deadline_at else None,
            "reserved_at": order.reserved_at.isoformat() if order.reserved_at else None,
            "picked_at": order.picked_at.isoformat() if order.picked_at else None,
        },
        "timing": {
            "glued_at": order.glued_at.isoformat() if order.glued_at else None,
            "cure_minutes": order.cure_minutes,
            "cure_done_at": order.cure_done_at.isoformat() if order.cure_done_at else None,
            "cure_remaining_seconds": cure_remaining_sec,
            "inspected_at": order.inspected_at.isoformat() if order.inspected_at else None,
            "inspection_note": order.inspection_note,
        },
        "disposition": order.disposition,
        "piece_id": order.piece_id,
        "lifecycle": lifecycle,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "approved_at": order.approved_at.isoformat() if order.approved_at else None,
    }


async def load_order(db: AsyncSession, order_id: int) -> SpliceOrder:
    # populate_existing: 工单在同一会话内可能已被读取过（例如创建后立即序列化），
    # 必须重新应用 selectinload，否则访问未加载的 segments 会触发懒加载 IO。
    order = await db.scalar(
        select(SpliceOrder)
        .where(SpliceOrder.id == order_id)
        .options(
            selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
            selectinload(SpliceOrder.allocations).selectinload(JointAllocation.bar),
            selectinload(SpliceOrder.allocations).selectinload(JointAllocation.connector),
            selectinload(SpliceOrder.requirement).selectinload(Requirement.lines),
        )
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    return order


async def list_orders(db: AsyncSession, requirement_id: int | None = None) -> list[SpliceOrder]:
    q = (
        select(SpliceOrder)
        .options(
            selectinload(SpliceOrder.segments).selectinload(SpliceSegment.bar),
            selectinload(SpliceOrder.allocations).selectinload(JointAllocation.bar),
            selectinload(SpliceOrder.allocations).selectinload(JointAllocation.connector),
            selectinload(SpliceOrder.requirement),
        )
        .execution_options(populate_existing=True)
        .order_by(SpliceOrder.id.desc())
    )
    if requirement_id is not None:
        q = q.where(SpliceOrder.requirement_id == requirement_id)
    return list((await db.scalars(q)).all())


async def demo_advance_cure(db: AsyncSession, order_id: int, *, user: User) -> dict:
    """仅用于演示：把固化完成时刻改到过去，让操作者验证验收/发货连贯性。

    生产环境默认关闭（CUTPLAN_DEMO_TIME_TRAVEL=0）；它不降低任何规则，
    固化的 30 分钟约束在 inspect_order/ship_order 中仍照常校验。
    """
    from ..config import settings as _settings

    if not _settings.demo_time_travel:
        raise DomainError(
            "演示推进固化计时未开启（生产默认关闭）；请等待真实 30 分钟或开启 CUTPLAN_DEMO_TIME_TRAVEL=1",
            code="demo_disabled",
        )
    order = await db.get(SpliceOrder, order_id)
    if order is None:
        raise DomainError("拼接工单不存在", code="not_found")
    if order.status != SpliceStatus.GLUED or order.cure_done_at is None:
        raise DomainError("只有固化中的工单才能推进固化计时", code="bad_status")
    order.cure_done_at = _now() - timedelta(seconds=1)
    order.evidence = {**(order.evidence or {}), "demo_cure_advanced_at": _now().isoformat()}
    await audit(db, actor=user, action="splice.demo_advance_cure", entity="splice_order", entity_id=order.id,
                payload={"note": "demo only"})
    await db.flush()
    return {"order_id": order.id, "cure_done_at": order.cure_done_at.isoformat(),
            "note": "已推进到固化完成（演示）；验收与发货仍需真实校验"}
