"""Domain model for the cut-to-length processing platform.

Physical facts about bar stock are stored per physical bar; anything that is
merely planned is stored on ``PlanSegment`` rows and never becomes saleable
inventory until it is actually cut, measured and accepted.
"""
from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

GRADES = ("A", "B", "C")


class Role(str, enum.Enum):
    PLANNER = "planner"       # 项目负责人 / 工艺员：录入需求、比较方案、签收
    PICKER = "picker"         # 领料员 / 工装员：扫码领料、领取拼接物料
    CUTTER = "cutter"         # 锯切员：开切、分刀报工
    JOINER = "joiner"         # 拼接工：胶接报工、固化计时
    INSPECTOR = "inspector"   # 余料/接头验收员


class BarStatus(str, enum.Enum):
    AVAILABLE = "available"     # 在库整材，可被认领
    RESERVED = "reserved"       # 领料已确认，物理锁定
    IN_PROCESS = "in_process"   # 已开切，不再是整材，永不回库
    CONSUMED = "consumed"       # 全部切完
    SCRAPPED = "scrapped"       # 报废


class PlanStatus(str, enum.Enum):
    DRAFT = "draft"
    APPROVED = "approved"       # 负责人批准，可生成领料单
    LOCKED = "locked"           # 领料已确认，计划不可再改
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class PickStatus(str, enum.Enum):
    PENDING = "pending"         # 待扫码确认
    CONFIRMED = "confirmed"     # 已锁定物理原材
    CANCELLED = "cancelled"


class PieceStatus(str, enum.Enum):
    PLANNED = "planned"
    CUT = "cut"                 # 已切出，待检/待签收
    ACCEPTED = "accepted"       # 项目签收
    REJECTED = "rejected"       # 实测不合格，进入补做
    SCRAPPED = "scrapped"


class RemnantStatus(str, enum.Enum):
    PLANNED = "planned"         # 排料图上的预计余料，不是库存
    CUT = "cut"                 # 已实际切出，待验收
    ACCEPTED = "accepted"       # 验收合格，取得独立可回用编号
    REJECTED = "rejected"       # 实测不足门槛或不合格
    SCRAPPED = "scrapped"


class SpliceStatus(str, enum.Enum):
    """拼接到成品的状态机。

    获批（客户确认外观有接头）→ 预留（一次锁定全部短料与连接件）→
    已领（工装员领取）→ 胶接（开始固化计时）→ 验收 → 发货。
    """

    DRAFT = "draft"
    APPROVED = "approved"
    RESERVED = "reserved"
    PICKED = "picked"
    GLUED = "glued"
    INSPECTION_PASSED = "inspection_passed"
    INSPECTION_FAILED = "inspection_failed"
    SHIPPED = "shipped"
    EXPIRED = "expired"          # 预留逾期，未领部分已释放并通知重排
    CANCELLED = "cancelled"


class AllocationState(str, enum.Enum):
    RESERVED = "reserved"
    PICKED = "picked"
    CONSUMED = "consumed"
    RELEASED = "released"


class Bar(Base):
    """A physical raw bar with a physical tag number."""

    __tablename__ = "bars"

    id: Mapped[int] = mapped_column(primary_key=True)
    tag: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    material: Mapped[str] = mapped_column(String(40), index=True)
    grade: Mapped[str] = mapped_column(String(4), index=True)
    nominal_length_mm: Mapped[int] = mapped_column(Integer)
    measured_length_mm: Mapped[int] = mapped_column(Integer)
    # [{start_mm, end_mm, reason}] — no finished piece may overlap them
    defect_zones: Mapped[list] = mapped_column(JSON, default=list)
    location: Mapped[str] = mapped_column(String(80), default="A-01")
    status: Mapped[str] = mapped_column(Enum(BarStatus, native_enum=False, length=20), default=BarStatus.AVAILABLE)
    source_remnant_id: Mapped[int | None] = mapped_column(ForeignKey("remnants.id"), nullable=True)
    # 已验收短料：只有经余料验收（或客户书面确认）的短料才允许进入拼接候选。
    # 完整整材（整材路线）不使用该标记。
    short_stock_accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("ix_bars_status_grade", "status", "grade"),)


class Requirement(Base):
    """A project demand for cut-to-length pieces."""

    __tablename__ = "requirements"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    project: Mapped[str] = mapped_column(String(120), index=True)
    material: Mapped[str] = mapped_column(String(40), default="Q235方钢")
    grade: Mapped[str] = mapped_column(String(4))
    substitutable_grades: Mapped[list] = mapped_column(JSON, default=list)
    length_mm: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    needed_by: Mapped[str] = mapped_column(String(20), default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    lines: Mapped[list[RequirementLine]] = relationship(
        back_populates="requirement", cascade="all, delete-orphan", lazy="selectin"
    )


class RequirementLine(Base):
    """One requested length inside a requirement; one line per length."""

    __tablename__ = "requirement_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id", ondelete="CASCADE"))
    length_mm: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    grade: Mapped[str] = mapped_column(String(4))
    substitutable_grades: Mapped[list] = mapped_column(JSON, default=list)

    requirement: Mapped[Requirement] = relationship(back_populates="lines", lazy="selectin")


class Plan(Base):
    """A cutting plan produced for one requirement under one strategy."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    strategy: Mapped[str] = mapped_column(String(24))          # min_material | remnant_focus
    strategy_label: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(Enum(PlanStatus, native_enum=False, length=20), default=PlanStatus.DRAFT)
    objective_note: Mapped[str] = mapped_column(Text, default="")
    # Structured cost / benefit explanation shown to the planner
    tradeoff: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    requirement: Mapped[Requirement] = relationship(lazy="selectin")
    bars: Mapped[list[PlanBar]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", lazy="selectin", order_by="PlanBar.seq"
    )


class PlanBar(Base):
    """One physical bar allocated to a plan, with planned cut order."""

    __tablename__ = "plan_bars"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id", ondelete="CASCADE"), index=True)
    bar_id: Mapped[int] = mapped_column(ForeignKey("bars.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=1)
    source_length_mm: Mapped[int] = mapped_column(Integer)
    # planned segmentation computed from source_length, kerf and defect zones
    segments: Mapped[list] = mapped_column(JSON, default=list)
    planned_piece_count: Mapped[int] = mapped_column(Integer, default=0)
    total_kerf_mm: Mapped[int] = mapped_column(Integer, default=0)
    planned_offcut_mm: Mapped[int] = mapped_column(Integer, default=0)
    reusable_offcut: Mapped[bool] = mapped_column(Boolean, default=False)

    plan: Mapped[Plan] = relationship(back_populates="bars", lazy="selectin")
    bar: Mapped[Bar] = relationship(lazy="selectin")


class Piece(Base):
    """A finished piece, planned first and then actually cut."""

    __tablename__ = "pieces"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True, index=True)
    plan_bar_id: Mapped[int | None] = mapped_column(ForeignKey("plan_bars.id"), nullable=True)
    bar_id: Mapped[int | None] = mapped_column(ForeignKey("bars.id"), nullable=True)
    grade: Mapped[str] = mapped_column(String(4))
    length_mm: Mapped[int] = mapped_column(Integer)
    cut_no: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 第几刀
    start_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(Enum(PieceStatus, native_enum=False, length=20), default=PieceStatus.PLANNED)
    replacement_for_piece_id: Mapped[int | None] = mapped_column(ForeignKey("pieces.id"), nullable=True)
    cut_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")


class Remnant(Base):
    """Offcut ledger. Only CUT+ACCEPTED remnants become reusable inventory."""

    __tablename__ = "remnants"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    origin_bar_id: Mapped[int] = mapped_column(ForeignKey("bars.id"), index=True)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    plan_bar_id: Mapped[int | None] = mapped_column(ForeignKey("plan_bars.id"), nullable=True)
    planned_length_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    measured_length_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(Enum(RemnantStatus, native_enum=False, length=20), default=RemnantStatus.PLANNED)
    defect_zones: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[str] = mapped_column(Text, default="")
    cut_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_stock_bar_id: Mapped[int | None] = mapped_column(ForeignKey("bars.id"), nullable=True)
    # 实际交付/丢失的短段（不足门槛时不得当作可回用库存）
    discarded_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)

    origin_bar: Mapped[Bar] = relationship(lazy="selectin", foreign_keys=[origin_bar_id])


class PickTicket(Base):
    """领料单. Physical bar ownership flips only on CONFIRMED."""

    __tablename__ = "pick_tickets"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    status: Mapped[str] = mapped_column(Enum(PickStatus, native_enum=False, length=20), default=PickStatus.PENDING)
    picked_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    plan: Mapped[Plan] = relationship(lazy="selectin")
    requirement: Mapped[Requirement] = relationship(lazy="selectin")
    bar_links: Mapped[list[PickBar]] = relationship(
        back_populates="ticket", cascade="all, delete-orphan", lazy="selectin"
    )


class PickBar(Base):
    """A physical bar claimed by a pick ticket — unique while active."""

    __tablename__ = "pick_bars"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("pick_tickets.id", ondelete="CASCADE"), index=True)
    bar_id: Mapped[int] = mapped_column(ForeignKey("bars.id"), index=True)
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scan_code: Mapped[str] = mapped_column(String(80), default="")

    ticket: Mapped[PickTicket] = relationship(back_populates="bar_links", lazy="selectin")
    bar: Mapped[Bar] = relationship(lazy="selectin")


class CutJob(Base):
    """A cutting job created when a picked bar is actually first cut."""

    __tablename__ = "cut_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    bar_id: Mapped[int] = mapped_column(ForeignKey("bars.id"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    plan_bar_id: Mapped[int] = mapped_column(ForeignKey("plan_bars.id"), index=True)
    pick_ticket_id: Mapped[int] = mapped_column(ForeignKey("pick_tickets.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|closed|cancelled
    # Length ledger: source = pieces + kerf + offcut + waste
    source_length_mm: Mapped[int] = mapped_column(Integer)
    cut_length_mm: Mapped[int] = mapped_column(Integer, default=0)
    kerf_total_mm: Mapped[int] = mapped_column(Integer, default=0)
    scrap_total_mm: Mapped[int] = mapped_column(Integer, default=0)
    offcut_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    bar: Mapped[Bar] = relationship(lazy="selectin")
    plan: Mapped[Plan] = relationship(lazy="selectin")
    plan_bar: Mapped[PlanBar] = relationship(lazy="selectin")


class CutEvent(Base):
    """分刀报工记录 (one saw pass = one piece + one kerf)."""

    __tablename__ = "cut_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    cut_job_id: Mapped[int] = mapped_column(ForeignKey("cut_jobs.id"), index=True)
    cut_no: Mapped[int] = mapped_column(Integer)
    piece_id: Mapped[int] = mapped_column(ForeignKey("pieces.id"))
    length_mm: Mapped[int] = mapped_column(Integer)
    kerf_mm: Mapped[int] = mapped_column(Integer)
    start_mm: Mapped[int] = mapped_column(Integer)
    end_mm: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("cut_job_id", "idempotency_key", name="uq_cut_event_idem"),
        UniqueConstraint("cut_job_id", "cut_no", name="uq_cut_event_cut_no"),
        UniqueConstraint("piece_id", name="uq_cut_event_piece"),
    )


class DeliveryItem(Base):
    """Project sign-off per cut piece (receipt by actual output)."""

    __tablename__ = "delivery_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    piece_id: Mapped[int] = mapped_column(ForeignKey("pieces.id"), unique=True, index=True)
    accepted: Mapped[bool] = mapped_column(Boolean, default=True)
    measured_length_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rework_required: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    signed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReworkTask(Base):
    """补做任务, raised from shortfall, rejects or a cancelled order."""

    __tablename__ = "rework_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    piece_id: Mapped[int | None] = mapped_column(ForeignKey("pieces.id"), nullable=True)
    missing_length_mm: Mapped[int] = mapped_column(Integer)
    grade: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    reason: Mapped[str] = mapped_column(String(40))   # shortfall|reject|cancel|under_min_remnant
    detail: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|planned|closed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SpliceConnector(Base):
    """连接件库存（按材质），拼接必须按材质匹配。"""

    __tablename__ = "splice_connectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    material: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(80), default="搭接连接件")
    unit_qty: Mapped[int] = mapped_column(Integer, default=20)     # 入库数
    reserved_qty: Mapped[int] = mapped_column(Integer, default=0)  # 拼接预留占用
    consumed_qty: Mapped[int] = mapped_column(Integer, default=0)  # 已实际领用
    note: Mapped[str] = mapped_column(Text, default="")

    @property
    def available_qty(self) -> int:
        return max(0, self.unit_qty - self.reserved_qty - self.consumed_qty)


class SpliceOrder(Base):
    """拼接制造申请/工单。整件净长、搭接接头、段序、连接件与固化验收全部落库。"""

    __tablename__ = "splice_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    requirement_line_id: Mapped[int | None] = mapped_column(ForeignKey("requirement_lines.id"), nullable=True)
    status: Mapped[str] = mapped_column(
        Enum(SpliceStatus, native_enum=False, length=24), default=SpliceStatus.DRAFT
    )
    # ---- 产品规则（虚构客户确认，服务端硬校验） ----
    net_length_mm: Mapped[int] = mapped_column(Integer, default=3000)
    max_joints: Mapped[int] = mapped_column(Integer, default=1)
    lap_mm: Mapped[int] = mapped_column(Integer, default=100)          # 搭接长度
    min_segment_mm: Mapped[int] = mapped_column(Integer, default=600)  # 每段净长下限
    forbidden_start_mm: Mapped[int] = mapped_column(Integer, default=1400)
    forbidden_end_mm: Mapped[int] = mapped_column(Integer, default=1600)
    cure_minutes: Mapped[int] = mapped_column(Integer, default=30)
    # ---- 实际选择 ----
    material: Mapped[str] = mapped_column(String(40), default="Q235方钢")
    grade: Mapped[str] = mapped_column(String(4), default="A")
    connector_material: Mapped[str] = mapped_column(String(40), default="")
    planned_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    strategy: Mapped[str] = mapped_column(String(24), default="splice")   # splice | whole_bar
    # ---- 客户确认外观（有接头） ----
    customer_accepted_joint_look: Mapped[bool] = mapped_column(Boolean, default=False)
    customer_accept_note: Mapped[str] = mapped_column(Text, default="")
    customer_accept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ---- 计算/证据 ----
    computed: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    whole_bar_source: Mapped[dict] = mapped_column(JSON, default=dict)
    # 拼接产出的成品（固化+接头验收通过后成为可签收成品，可回查全部来源）
    piece_id: Mapped[int | None] = mapped_column(ForeignKey("pieces.id"), nullable=True)
    # ---- 内部用料承诺（预留策略协议，二选一） ----
    commitment_policy: Mapped[str] = mapped_column(String(24), default="approval_reserve")
    commit_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    picked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ---- 胶接/固化/验收 ----
    glued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cure_done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    inspected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    inspection_note: Mapped[str] = mapped_column(Text, default="")
    # 撤单只进成品处置，不得把已用短料自动归还为未用库存
    disposition: Mapped[str] = mapped_column(String(40), default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    requirement: Mapped[Requirement] = relationship(lazy="selectin")
    segments: Mapped[list[SpliceSegment]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin", order_by="SpliceSegment.seq"
    )
    allocations: Mapped[list[JointAllocation]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin", order_by="JointAllocation.id"
    )


class SpliceSegment(Base):
    """拼接段序：每段的实际短料、成品内净长、成品内覆盖区间、搭接方向。"""

    __tablename__ = "splice_segments"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("splice_orders.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    bar_id: Mapped[int] = mapped_column(ForeignKey("bars.id"), index=True)
    net_length_mm: Mapped[int] = mapped_column(Integer)       # 段净长（不含搭接）
    finished_start_mm: Mapped[int] = mapped_column(Integer)   # 成品内起点
    finished_end_mm: Mapped[int] = mapped_column(Integer)     # 成品内终点（含搭接覆盖）
    lap_from_previous_mm: Mapped[int] = mapped_column(Integer, default=0)
    joint_start_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 本段与下一段接头在成品内的覆盖起点
    joint_end_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    connector_serial: Mapped[str] = mapped_column(String(60), default="")
    note: Mapped[str] = mapped_column(Text, default="")

    order: Mapped[SpliceOrder] = relationship(back_populates="segments", lazy="selectin")
    bar: Mapped[Bar] = relationship(lazy="selectin")


class JointAllocation(Base):
    """一次拼接对物料/连接件的实际占用记录，也是“可回查来源”的证据。"""

    __tablename__ = "joint_allocations"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("splice_orders.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))          # short_bar | connector
    bar_id: Mapped[int | None] = mapped_column(ForeignKey("bars.id"), nullable=True)
    connector_id: Mapped[int | None] = mapped_column(ForeignKey("splice_connectors.id"), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(
        Enum(AllocationState, native_enum=False, length=20), default=AllocationState.RESERVED
    )
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    picked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")

    order: Mapped[SpliceOrder] = relationship(back_populates="allocations", lazy="selectin")
    bar: Mapped[Bar] = relationship(lazy="selectin")
    connector: Mapped[SpliceConnector] = relationship(lazy="selectin")


class JointReport(Base):
    """接头验收 / 胶接报工记录（幂等）。"""

    __tablename__ = "joint_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("splice_orders.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))          # glue | inspection
    idempotency_key: Mapped[str] = mapped_column(String(80))
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("order_id", "kind", "idempotency_key", name="uq_joint_report_idem"),
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(60))
    role: Mapped[str] = mapped_column(Enum(Role, native_enum=False, length=20))
    password_hash: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    """Append-only ledger of every stock-moving action."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    entity: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
