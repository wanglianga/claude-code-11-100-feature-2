from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db import get_db
from ..deps import current_user, require_roles, role_value
from ..models import (
    Bar,
    BarStatus,
    CutEvent,
    CutJob,
    DeliveryItem,
    PickBar,
    PickStatus,
    PickTicket,
    Piece,
    PieceStatus,
    Plan,
    PlanBar,
    PlanStatus,
    Remnant,
    RemnantStatus,
    Requirement,
    ReworkTask,
    User,
)
from ..services import execution, planning
from ..services.common import DomainError, bar_snapshot_dict, plan_public_dict, recompute_requirement_progress
from ..security import create_token, verify_password

router = APIRouter(prefix="/api")


def settings_default_commitment() -> str:
    from ..config import settings

    return settings.splice_default_commitment


def _conflict(exc: DomainError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"message": exc.message, "code": exc.code, **exc.extra},
    )


# --------------------------------------------------------------------------- auth


class LoginIn(BaseModel):
    username: str
    password: str


@router.post("/auth/login")
async def login(body: LoginIn, db: AsyncSession = Depends(get_db)):
    user = await db.scalar(select(User).where(User.username == body.username))
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    token = create_token(user.id, user.username, user.role)
    return {
        "token": token,
        "user": {"id": user.id, "username": user.username, "display_name": user.display_name,
                 "role": role_value(user.role)},
    }


@router.get("/auth/me")
async def me(user: User = Depends(current_user)):
    return {"id": user.id, "username": user.username, "display_name": user.display_name,
            "role": role_value(user.role)}


# ------------------------------------------------------------------------ inventory


@router.get("/inventory/bars")
async def list_bars(
    status: str | None = None,
    material: str | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
):
    q = select(Bar).order_by(Bar.tag)
    if status:
        q = q.where(Bar.status == status)
    if material:
        q = q.where(Bar.material == material)
    bars = (await db.scalars(q)).all()
    out = []
    for b in bars:
        item = await bar_snapshot_dict(db, b)
        out.append(item)
    summary = {
        "available_bars": len([b for b in bars if b.status == BarStatus.AVAILABLE]),
        "available_total_mm": sum(b.measured_length_mm for b in bars if b.status == BarStatus.AVAILABLE),
        "reserved_bars": len([b for b in bars if b.status == BarStatus.RESERVED]),
        "in_process_bars": len([b for b in bars if b.status == BarStatus.IN_PROCESS]),
        "consumed_bars": len([b for b in bars if b.status == BarStatus.CONSUMED]),
    }
    return {"summary": summary, "bars": out}


@router.get("/inventory/remnants")
async def list_remnants(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
):
    rems = (await db.scalars(select(Remnant).order_by(Remnant.id.desc()))).all()
    return {
        "summary": {
            "planned_only": len([r for r in rems if r.status == RemnantStatus.PLANNED]),
            "awaiting_inspection": len([r for r in rems if r.status == RemnantStatus.CUT]),
            "reusable_stock": len([r for r in rems if r.status == RemnantStatus.ACCEPTED]),
            "reusable_total_mm": sum(
                r.measured_length_mm or 0 for r in rems if r.status == RemnantStatus.ACCEPTED
            ),
            "rejected_below_threshold": len([r for r in rems if r.status == RemnantStatus.REJECTED]),
            "note": "预计余料(planned)不计入可回用库存；只有 accepted 才生成独立原材编号",
        },
        "remnants": [
            {
                "id": r.id,
                "code": r.code,
                "origin_bar_id": r.origin_bar_id,
                "origin_bar_tag": r.origin_bar.tag if r.origin_bar else None,
                "plan_bar_id": r.plan_bar_id,
                "planned_length_mm": r.planned_length_mm,
                "measured_length_mm": r.measured_length_mm,
                "status": r.status,
                "discarded_mm": r.discarded_mm,
                "accepted_stock_bar_id": r.accepted_stock_bar_id,
                "note": r.note,
                "is_inventory": r.status == RemnantStatus.ACCEPTED,
            }
            for r in rems
        ],
    }


# --------------------------------------------------------------------- requirements


class LineIn(BaseModel):
    length_mm: int = Field(gt=0)
    quantity: int = Field(gt=0)
    grade: str = "A"
    substitutable_grades: list[str] = []


class RequirementIn(BaseModel):
    project: str
    code: str | None = None
    material: str = "Q235方钢"
    needed_by: str = ""
    lines: list[LineIn]


@router.post("/requirements")
async def create_requirement(
    body: RequirementIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("planner")),
):
    try:
        req = await planning.create_requirement(
            db,
            project=body.project,
            code=body.code,
            material=body.material,
            needed_by=body.needed_by,
            lines=[line.model_dump() for line in body.lines],
            user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return {
        "id": req.id,
        "code": req.code,
        "project": req.project,
        "material": req.material,
        "needed_by": req.needed_by,
        "lines": [
            {"id": l.id, "length_mm": l.length_mm, "quantity": l.quantity, "grade": l.grade,
             "substitutable_grades": l.substitutable_grades}
            for l in req.lines
        ],
    }


@router.get("/requirements")
async def list_requirements(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    reqs = (await db.scalars(select(Requirement).order_by(Requirement.id.desc()))).all()
    out = []
    for r in reqs:
        progress = await recompute_requirement_progress(db, r.id)
        plans = (await db.scalars(select(Plan).where(Plan.requirement_id == r.id, Plan.status != PlanStatus.CANCELLED))).all()
        out.append(
            {
                "id": r.id,
                "code": r.code,
                "project": r.project,
                "material": r.material,
                "needed_by": r.needed_by,
                "lines": [
                    {"id": l.id, "length_mm": l.length_mm, "quantity": l.quantity, "grade": l.grade,
                     "substitutable_grades": l.substitutable_grades}
                    for l in r.lines
                ],
                "plans": [{"id": p.id, "strategy": p.strategy, "status": p.status,
                           "strategy_label": p.strategy_label} for p in plans],
                "progress": progress,
            }
        )
    return {"requirements": out}


@router.get("/requirements/{requirement_id}")
async def get_requirement(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
):
    req = await db.get(Requirement, requirement_id)
    if req is None:
        raise HTTPException(404, "需求不存在")
    progress = await recompute_requirement_progress(db, requirement_id)
    pieces = (
        await db.scalars(
            select(Piece).where(Piece.requirement_id == requirement_id).order_by(Piece.id)
        )
    ).all()
    deliveries = {d.piece_id: d for d in (await db.scalars(select(DeliveryItem))).all()}
    plans = (
        await db.scalars(
            select(Plan)
            .where(Plan.requirement_id == requirement_id)
            .options(
                selectinload(Plan.bars).selectinload(PlanBar.bar),
                selectinload(Plan.requirement).selectinload(Requirement.lines),
            )
            .order_by(Plan.id)
        )
    ).all()
    tickets = (
        await db.scalars(
            select(PickTicket)
            .where(PickTicket.requirement_id == requirement_id)
            .options(selectinload(PickTicket.bar_links).selectinload(PickBar.bar))
            .order_by(PickTicket.id)
        )
    ).all()
    jobs = (
        await db.scalars(
            select(CutJob)
            .where(CutJob.plan_id.in_([p.id for p in plans]))
            .options(selectinload(CutJob.bar))
            .order_by(CutJob.id)
        )
    ).all() if plans else []
    active_plans = [p for p in plans if p.status != PlanStatus.CANCELLED]
    cancelled_plans = [p for p in plans if p.status == PlanStatus.CANCELLED]
    return {
        "id": req.id,
        "code": req.code,
        "project": req.project,
        "material": req.material,
        "needed_by": req.needed_by,
        "created_at": req.created_at.isoformat() if req.created_at else None,
        "lines": [
            {"id": l.id, "length_mm": l.length_mm, "quantity": l.quantity, "grade": l.grade,
             "substitutable_grades": l.substitutable_grades}
            for l in req.lines
        ],
        "plans": [plan_public_dict(p, req) for p in active_plans],
        "cancelled_plans": [
            {"id": p.id, "strategy": p.strategy, "strategy_label": p.strategy_label,
             "picked_total_mm": (p.summary or {}).get("picked_total_mm")}
            for p in cancelled_plans
        ],
        "pick_tickets": [
            {
                "id": t.id,
                "code": t.code,
                "status": t.status,
                "plan_id": t.plan_id,
                "bars": [{"tag": l.bar.tag, "bar_id": l.bar_id, "scanned": l.scanned_at is not None} for l in t.bar_links],
                "cancelled_reason": t.cancelled_reason,
            }
            for t in tickets
        ],
        "cut_jobs": [
            {
                "id": j.id,
                "code": j.code,
                "status": j.status,
                "bar_tag": j.bar.tag,
                "plan_bar_id": j.plan_bar_id,
                "source_length_mm": j.source_length_mm,
                "cut_length_mm": j.cut_length_mm,
                "kerf_total_mm": j.kerf_total_mm,
                "scrap_total_mm": j.scrap_total_mm,
                "offcut_mm": j.offcut_mm,
            }
            for j in jobs
        ],
        "pieces": [
            {
                "id": p.id,
                "code": p.code,
                "length_mm": p.length_mm,
                "grade": p.grade,
                "status": p.status,
                "cut_no": p.cut_no,
                "bar_id": p.bar_id,
                "plan_id": p.plan_id,
                "note": p.note,
                "signed": deliveries.get(p.id).accepted if deliveries.get(p.id) else None,
            }
            for p in pieces
        ],
        "splice_orders": [
            splice_service.order_public_dict(o)
            for o in await splice_service.list_orders(db, requirement_id=requirement_id)
        ],
        "progress": progress,
    }


# ---------------------------------------------------------------------------- plans


class PlanGenIn(BaseModel):
    allow_mixed: bool = False
    # Optional: restrict planning to specific physical tags (reproduce a manual case)
    bar_tags: list[str] | None = None


@router.post("/requirements/{requirement_id}/plans")
async def generate_plans(
    requirement_id: int,
    body: PlanGenIn | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("planner")),
):
    req = await db.get(Requirement, requirement_id, options=[selectinload(Requirement.lines)])
    if req is None:
        raise HTTPException(404, "需求不存在")
    try:
        result = await planning.generate_plans(
            db,
            req,
            user,
            allow_mixed=bool(body and body.allow_mixed),
            bar_tags=(body.bar_tags if body else None),
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    if not result.get("feasible"):
        raise HTTPException(422, detail={"message": "无法排料", "code": "infeasible", "detail": result.get("error")})
    return result


@router.get("/plans/{plan_id}")
async def get_plan(plan_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    plan = await db.get(
        Plan,
        plan_id,
        options=[
            selectinload(Plan.bars).selectinload(PlanBar.bar),
            selectinload(Plan.requirement).selectinload(Requirement.lines),
        ],
    )
    if plan is None:
        raise HTTPException(404, "方案不存在")
    data = plan_public_dict(plan)
    pieces = (
        await db.scalars(select(Piece).where(Piece.plan_id == plan.id).order_by(Piece.plan_bar_id, Piece.cut_no))
    ).all()
    data["pieces"] = [
        {"id": p.id, "code": p.code, "length_mm": p.length_mm, "cut_no": p.cut_no,
         "plan_bar_id": p.plan_bar_id, "status": p.status, "start_mm": p.start_mm, "end_mm": p.end_mm}
        for p in pieces
    ]
    return data


@router.post("/plans/{plan_id}/approve")
async def approve_plan(plan_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("planner"))):
    try:
        plan = await planning.approve_plan(db, plan_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return {"id": plan.id, "status": plan.status, "approved_at": plan.approved_at.isoformat() if plan.approved_at else None}


@router.post("/plans/{plan_id}/pick-tickets")
async def create_pick_ticket(
    plan_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("planner", "picker")),
):
    try:
        ticket = await planning.create_pick_ticket(db, plan_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return {
        "id": ticket.id,
        "code": ticket.code,
        "status": ticket.status,
        "plan_id": ticket.plan_id,
        "bars": [{"tag": l.bar.tag, "bar_id": l.bar_id, "length_mm": l.bar.measured_length_mm} for l in ticket.bar_links],
    }


# ---------------------------------------------------------------------- pick tickets


@router.get("/pick-tickets")
async def list_pick_tickets(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    tickets = (
        await db.scalars(
            select(PickTicket)
            .options(selectinload(PickTicket.bar_links).selectinload(PickBar.bar),
                     selectinload(PickTicket.plan), selectinload(PickTicket.requirement))
            .order_by(PickTicket.id.desc())
        )
    ).all()
    return {
        "tickets": [
            {
                "id": t.id,
                "code": t.code,
                "status": t.status,
                "plan_id": t.plan_id,
                "plan_strategy": t.plan.strategy if t.plan else None,
                "requirement_code": t.requirement.code if t.requirement else None,
                "project": t.requirement.project if t.requirement else None,
                "bars": [
                    {"tag": l.bar.tag, "length_mm": l.bar.measured_length_mm, "scanned": l.scanned_at is not None}
                    for l in t.bar_links
                ],
            }
            for t in tickets
        ]
    }


@router.get("/pick-tickets/{ticket_id}")
async def get_pick_ticket(ticket_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    t = await db.get(
        PickTicket,
        ticket_id,
        options=[selectinload(PickTicket.bar_links).selectinload(PickBar.bar),
                 selectinload(PickTicket.plan), selectinload(PickTicket.requirement)],
    )
    if t is None:
        raise HTTPException(404, "领料单不存在")
    return {
        "id": t.id,
        "code": t.code,
        "status": t.status,
        "plan_id": t.plan_id,
        "requirement": {"id": t.requirement.id, "code": t.requirement.code, "project": t.requirement.project},
        "bars": [
            {
                "bar_id": l.bar_id,
                "tag": l.bar.tag,
                "grade": l.bar.grade,
                "length_mm": l.bar.measured_length_mm,
                "scanned": l.scanned_at is not None,
                "scan_code": l.scan_code,
                "status": l.bar.status,
            }
            for l in t.bar_links
        ],
    }


class ScanIn(BaseModel):
    scan_code: str


@router.post("/pick-tickets/{ticket_id}/scan")
async def scan(ticket_id: int, body: ScanIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("picker"))):
    try:
        result = await planning.scan_pick_bar(db, ticket_id, body.scan_code, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


@router.post("/pick-tickets/{ticket_id}/confirm")
async def confirm(ticket_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("picker"))):
    try:
        result = await planning.confirm_pick_ticket(db, ticket_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class CancelIn(BaseModel):
    reason: str = ""


@router.post("/pick-tickets/{ticket_id}/cancel")
async def cancel_ticket(
    ticket_id: int,
    body: CancelIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("picker", "planner")),
):
    try:
        result = await planning.cancel_pick_ticket(db, ticket_id, body.reason or "未说明原因", user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


# ------------------------------------------------------------------------- cut jobs


@router.get("/cut-ready")
async def cut_ready(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """Plan bars that are picked (locked) and can be started by the saw operator."""
    tickets = (
        await db.scalars(
            select(PickTicket)
            .where(PickTicket.status == PickStatus.CONFIRMED)
            .options(
                selectinload(PickTicket.bar_links).selectinload(PickBar.bar),
                selectinload(PickTicket.plan).selectinload(Plan.bars).selectinload(PlanBar.bar),
                selectinload(PickTicket.requirement),
            )
            .order_by(PickTicket.id.desc())
        )
    ).all()
    out = []
    for t in tickets:
        if not t.plan:
            continue
        open_jobs = {
            j.plan_bar_id: j
            for j in (
                await db.scalars(select(CutJob).where(CutJob.pick_ticket_id == t.id, CutJob.status == "open"))
            ).all()
        }
        done_bar_ids = {
            j.plan_bar_id
            for j in (await db.scalars(select(CutJob).where(CutJob.pick_ticket_id == t.id, CutJob.status == "closed"))).all()
        }
        for pb in sorted(t.plan.bars, key=lambda x: x.seq):
            if pb.bar_id not in {l.bar_id for l in t.bar_links}:
                continue
            if pb.id in done_bar_ids:
                continue
            job = open_jobs.get(pb.id)
            out.append(
                {
                    "ticket_id": t.id,
                    "ticket_code": t.code,
                    "plan_id": t.plan_id,
                    "strategy": t.plan.strategy,
                    "strategy_label": t.plan.strategy_label,
                    "requirement_id": t.requirement_id,
                    "requirement_code": t.requirement.code if t.requirement else None,
                    "project": t.requirement.project if t.requirement else None,
                    "plan_bar_id": pb.id,
                    "bar_tag": pb.bar.tag,
                    "bar_status": pb.bar.status,
                    "length_mm": pb.source_length_mm,
                    "seq": pb.seq,
                    "planned_piece_count": pb.planned_piece_count,
                    "planned_offcut_mm": pb.planned_offcut_mm,
                    "open_job_id": job.id if job else None,
                }
            )
    return {"items": out}


@router.post("/plan-bars/{plan_bar_id}/start")
async def start_job(plan_bar_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("cutter"))):
    try:
        job = await execution.start_cut_job(db, plan_bar_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return {"id": job.id, "code": job.code, "status": job.status, "source_length_mm": job.source_length_mm}


@router.get("/cut-jobs")
async def list_jobs(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    jobs = (
        await db.scalars(
            select(CutJob)
            .options(
                selectinload(CutJob.bar), selectinload(CutJob.plan_bar),
                selectinload(CutJob.plan).selectinload(Plan.requirement),
            )
            .order_by(CutJob.id.desc())
        )
    ).all()
    out = []
    for j in jobs:
        out.append(
            {
                "id": j.id,
                "code": j.code,
                "status": j.status,
                "bar_tag": j.bar.tag,
                "plan_id": j.plan_id,
                "plan_bar_id": j.plan_bar_id,
                "requirement_code": j.plan.requirement.code if j.plan and j.plan.requirement else None,
                "project": j.plan.requirement.project if j.plan and j.plan.requirement else None,
                "source_length_mm": j.source_length_mm,
                "cut_length_mm": j.cut_length_mm,
                "kerf_total_mm": j.kerf_total_mm,
                "scrap_total_mm": j.scrap_total_mm,
                "offcut_mm": j.offcut_mm,
                "remaining_mm": j.source_length_mm - j.cut_length_mm - j.kerf_total_mm - j.scrap_total_mm - (j.offcut_mm or 0),
            }
        )
    return {"jobs": out}


@router.get("/cut-jobs/{job_id}")
async def get_job(job_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    job = await db.get(
        CutJob,
        job_id,
        options=[
            selectinload(CutJob.bar), selectinload(CutJob.plan_bar),
            selectinload(CutJob.plan).selectinload(Plan.requirement),
        ],
    )
    if job is None:
        raise HTTPException(404, "作业不存在")
    events = (await db.scalars(select(CutEvent).where(CutEvent.cut_job_id == job.id).order_by(CutEvent.cut_no))).all()
    pieces = (
        await db.scalars(select(Piece).where(Piece.plan_bar_id == job.plan_bar_id).order_by(Piece.cut_no))
    ).all()
    plan_bar = job.plan_bar
    return {
        "id": job.id,
        "code": job.code,
        "status": job.status,
        "bar": {"id": job.bar.id, "tag": job.bar.tag, "grade": job.bar.grade,
                "length_mm": job.bar.measured_length_mm, "defect_zones": job.bar.defect_zones},
        "plan_id": job.plan_id,
        "requirement": {"id": job.plan.requirement.id, "code": job.plan.requirement.code,
                        "project": job.plan.requirement.project} if job.plan and job.plan.requirement else None,
        "plan_bar": {
            "id": plan_bar.id,
            "source_length_mm": plan_bar.source_length_mm,
            "segments": plan_bar.segments,
        } if plan_bar else None,
        "source_length_mm": job.source_length_mm,
        "cut_length_mm": job.cut_length_mm,
        "kerf_total_mm": job.kerf_total_mm,
        "scrap_total_mm": job.scrap_total_mm,
        "offcut_mm": job.offcut_mm,
        "remaining_mm": job.source_length_mm - job.cut_length_mm - job.kerf_total_mm - job.scrap_total_mm - (job.offcut_mm or 0),
        "events": [
            {"id": e.id, "cut_no": e.cut_no, "piece_id": e.piece_id, "length_mm": e.length_mm,
             "kerf_mm": e.kerf_mm, "start_mm": e.start_mm, "end_mm": e.end_mm,
             "idempotency_key": e.idempotency_key, "created_at": e.created_at.isoformat() if e.created_at else None}
            for e in events
        ],
        "pieces": [
            {"id": p.id, "code": p.code, "length_mm": p.length_mm, "cut_no": p.cut_no,
             "status": p.status, "start_mm": p.start_mm, "end_mm": p.end_mm}
            for p in pieces
        ],
        "next_piece": next(({"id": p.id, "code": p.code, "length_mm": p.length_mm, "cut_no": p.cut_no}
                            for p in pieces if p.status == PieceStatus.PLANNED), None),
    }


class ReportCutIn(BaseModel):
    piece_id: int
    idempotency_key: str
    measured_length_mm: int | None = None
    note: str = ""


@router.post("/cut-jobs/{job_id}/report")
async def report(job_id: int, body: ReportCutIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("cutter"))):
    try:
        result = await execution.report_cut(
            db, job_id, piece_id=body.piece_id, idempotency_key=body.idempotency_key,
            measured_length_mm=body.measured_length_mm, note=body.note, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class CloseJobIn(BaseModel):
    measured_offcut_mm: int | None = None
    note: str = ""
    scrap_reason: str = ""


@router.post("/cut-jobs/{job_id}/close")
async def close_job(job_id: int, body: CloseJobIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles("cutter"))):
    try:
        result = await execution.close_cut_job(
            db, job_id, measured_offcut_mm=body.measured_offcut_mm, note=body.note,
            scrap_reason=body.scrap_reason, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


# ------------------------------------------------------------------------- remnants


class AcceptRemnantIn(BaseModel):
    measured_length_mm: int
    grade: str | None = None
    defect_zones: list[dict] = []
    note: str = ""


@router.post("/remnants/{remnant_id}/accept")
async def accept_remnant(
    remnant_id: int,
    body: AcceptRemnantIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("inspector")),
):
    try:
        result = await execution.accept_remnant(
            db, remnant_id, measured_length_mm=body.measured_length_mm, grade=body.grade,
            defect_zones=body.defect_zones, note=body.note, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


# ------------------------------------------------------------------------ deliveries


class DeliveryItemIn(BaseModel):
    piece_id: int
    accepted: bool = True
    measured_length_mm: int | None = None
    rework_required: bool = False
    note: str = ""


class DeliveryIn(BaseModel):
    items: list[DeliveryItemIn]
    note: str = ""


@router.post("/requirements/{requirement_id}/deliveries")
async def sign(
    requirement_id: int,
    body: DeliveryIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles("planner")),
):
    try:
        result = await execution.sign_delivery(
            db, requirement_id,
            items=[i.model_dump() for i in body.items],
            note=body.note, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


@router.get("/rework-tasks")
async def list_rework(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    tasks = (await db.scalars(select(ReworkTask).order_by(ReworkTask.id.desc()))).all()
    reqs = {r.id: r for r in (await db.scalars(select(Requirement))).all()}
    return {
        "tasks": [
            {
                "id": t.id,
                "requirement_id": t.requirement_id,
                "requirement_code": reqs[t.requirement_id].code if t.requirement_id in reqs else None,
                "project": reqs[t.requirement_id].project if t.requirement_id in reqs else None,
                "piece_id": t.piece_id,
                "length_mm": t.missing_length_mm,
                "quantity": t.quantity,
                "grade": t.grade,
                "reason": t.reason,
                "detail": t.detail,
                "status": t.status,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in tasks
        ]
    }


@router.get("/dashboard")
async def dashboard(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    reqs = (await db.scalars(select(Requirement).order_by(Requirement.id.desc()))).all()
    bars = (await db.scalars(select(Bar))).all()
    rems = (await db.scalars(select(Remnant))).all()
    tasks = (await db.scalars(select(ReworkTask).where(ReworkTask.status != "closed"))).all()
    return {
        "requirements": [
            {"id": r.id, "code": r.code, "project": r.project, "lines": [
                {"length_mm": l.length_mm, "quantity": l.quantity} for l in r.lines]}
            for r in reqs
        ],
        "inventory": {
            "available_bars": len([b for b in bars if b.status == BarStatus.AVAILABLE]),
            "available_total_mm": sum(b.measured_length_mm for b in bars if b.status == BarStatus.AVAILABLE),
            "reserved": len([b for b in bars if b.status == BarStatus.RESERVED]),
            "in_process": len([b for b in bars if b.status == BarStatus.IN_PROCESS]),
            "consumed": len([b for b in bars if b.status == BarStatus.CONSUMED]),
        },
        "remnants": {
            "planned_not_inventory": len([r for r in rems if r.status == RemnantStatus.PLANNED]),
            "awaiting_inspection": len([r for r in rems if r.status == RemnantStatus.CUT]),
            "reusable_stock": len([r for r in rems if r.status == RemnantStatus.ACCEPTED]),
            "reusable_total_mm": sum(r.measured_length_mm or 0 for r in rems if r.status == RemnantStatus.ACCEPTED),
        },
        "open_rework_tasks": len(tasks),
    }


@router.get("/users")
async def list_users(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    users = (await db.scalars(select(User).order_by(User.id))).all()
    return {"users": [{"id": u.id, "username": u.username, "display_name": u.display_name,
                       "role": role_value(u.role)} for u in users]}


# ------------------------------------------------------------- splice manufacturing
#
# 拼接：实际短料 → 段序/裁短 → 成品净长/搭接覆盖/接头数/连接件 → 客户确认有接头外观
# → 生成工单 → 批准（按协议预留或临领锁定）→ 领取 → 胶接（固化 30 分钟）→ 接头验收 → 发货。
# 产品规则由客户虚构确认，服务端硬校验，前端不得改写。

from datetime import datetime  # noqa: E402

from ..services import splice as splice_service  # noqa: E402


@router.get("/splice/catalog")
async def splice_catalog(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    short_stock = await splice_service.list_accepted_short_stock(db)
    connectors = await splice_service.list_connectors(db)
    return {
        "rules": splice_service.rules_dict(),
        "policies": [
            {"key": "approval_reserve", "label": splice_service.POLICY_LABELS["approval_reserve"],
             "desc": "方案获批后一次预留短料与连接件至约定开工时刻；逾期未领释放未领部分并通知重排。"
                     "车间更易按批准时刻开工，但会挡住其他可马上加工的订单。"},
            {"key": "allot_on_pick", "label": splice_service.POLICY_LABELS["allot_on_pick"],
             "desc": "获批只保存不占料的方案，工装员领取时再同时锁定全部材料。减少闲置预留，"
                     "但获批方案可能因短料先被使用而失去可执行性。"},
        ],
        "short_stock": [
            {"bar_id": b.id, "tag": b.tag, "material": b.material, "grade": b.grade,
             "measured_length_mm": b.measured_length_mm, "status": b.status,
             "location": b.location, "note": b.note}
            for b in short_stock
        ],
        "connectors": [
            {"id": c.id, "code": c.code, "material": c.material, "name": c.name,
             "unit_qty": c.unit_qty, "reserved_qty": c.reserved_qty,
             "consumed_qty": c.consumed_qty, "available_qty": c.available_qty}
            for c in connectors
        ],
    }


class SpliceEvaluateIn(BaseModel):
    requirement_id: int | None = None
    requirement_line_id: int | None = None
    segment_bar_ids: list[int]
    segment_net_lengths: list[int] | None = None
    material: str | None = None
    grade: str | None = None
    allowed_grades: list[str] | None = None
    connector_material: str | None = None


@router.post("/splice/evaluate")
async def splice_evaluate(body: SpliceEvaluateIn, db: AsyncSession = Depends(get_db),
                          user: User = Depends(current_user)):
    try:
        return await splice_service.evaluate(
            db, requirement_id=body.requirement_id,
            segment_bar_ids=body.segment_bar_ids,
            segment_net_lengths=body.segment_net_lengths,
            material=body.material, grade=body.grade, allowed_grades=body.allowed_grades,
            connector_material=body.connector_material,
            requirement_line_id=body.requirement_line_id,
        )
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc


class SpliceCreateIn(BaseModel):
    requirement_id: int
    requirement_line_id: int | None = None
    segment_bar_ids: list[int]
    segment_net_lengths: list[int] | None = None
    material: str | None = None
    grade: str | None = None
    allowed_grades: list[str] | None = None
    connector_material: str | None = None
    commitment_policy: str | None = None  # 缺省取 CUTPLAN_SPLICE_DEFAULT_COMMITMENT
    planned_start_at: datetime | None = None
    customer_accepted_joint_look: bool = False
    customer_accept_note: str = ""


@router.post("/splice/orders")
async def splice_create(body: SpliceCreateIn, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_roles("planner"))):
    try:
        order = await splice_service.create_order(
            db, requirement_id=body.requirement_id,
            requirement_line_id=body.requirement_line_id,
            segment_bar_ids=body.segment_bar_ids,
            segment_net_lengths=body.segment_net_lengths,
            material=body.material, grade=body.grade, allowed_grades=body.allowed_grades,
            connector_material=body.connector_material,
            commitment_policy=body.commitment_policy or settings_default_commitment(),
            planned_start_at=body.planned_start_at,
            customer_accepted_joint_look=body.customer_accepted_joint_look,
            customer_accept_note=body.customer_accept_note,
            user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    loaded = await splice_service.load_order(db, order.id)
    return splice_service.order_public_dict(loaded)


@router.get("/splice/orders")
async def splice_orders(requirement_id: int | None = None, db: AsyncSession = Depends(get_db),
                        user: User = Depends(current_user)):
    orders = await splice_service.list_orders(db, requirement_id=requirement_id)
    return {"orders": [splice_service.order_public_dict(o) for o in orders]}


@router.get("/splice/orders/{order_id}")
async def splice_order(order_id: int, db: AsyncSession = Depends(get_db),
                       user: User = Depends(current_user)):
    try:
        order = await splice_service.load_order(db, order_id)
    except DomainError as exc:
        raise HTTPException(404, exc.message)
    return splice_service.order_public_dict(order)


class SpliceReviseIn(BaseModel):
    segment_bar_ids: list[int]
    segment_net_lengths: list[int] | None = None
    connector_material: str | None = None
    customer_accept_note: str = "改料后客户仍确认有接头外观"


@router.post("/splice/orders/{order_id}/revise")
async def splice_revise(order_id: int, body: SpliceReviseIn, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_roles("planner"))):
    try:
        order = await splice_service.revise_order(
            db, order_id, segment_bar_ids=body.segment_bar_ids,
            segment_net_lengths=body.segment_net_lengths,
            connector_material=body.connector_material,
            customer_accepted_joint_look=True,
            customer_accept_note=body.customer_accept_note,
            user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    loaded = await splice_service.load_order(db, order.id)
    return splice_service.order_public_dict(loaded)


@router.post("/splice/orders/{order_id}/approve")
async def splice_approve(order_id: int, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require_roles("planner"))):
    try:
        result = await splice_service.approve_order(db, order_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    order = await splice_service.load_order(db, result["order"].id)
    return {
        "status": order.status,
        "already": result["already"],
        "reservation": result.get("reservation"),
        "order": splice_service.order_public_dict(order),
    }


@router.post("/splice/orders/{order_id}/reserve")
async def splice_reserve(order_id: int, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require_roles("planner", "picker"))):
    try:
        result = await splice_service.reserve_order(db, order_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    order = await splice_service.load_order(db, order_id)
    return {"reservation": result, "order": splice_service.order_public_dict(order)}


@router.post("/splice/orders/{order_id}/pick")
async def splice_pick(order_id: int, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_roles("picker"))):
    try:
        result = await splice_service.pick_order(db, order_id, user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    order = await splice_service.load_order(db, order_id)
    return {**result, "order": splice_service.order_public_dict(order)}


class GlueIn(BaseModel):
    idempotency_key: str
    note: str = ""


@router.post("/splice/orders/{order_id}/glue")
async def splice_glue(order_id: int, body: GlueIn, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_roles("joiner", "cutter"))):
    try:
        result = await splice_service.glue_order(
            db, order_id, idempotency_key=body.idempotency_key, note=body.note, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class SpliceInspectIn(BaseModel):
    passed: bool
    idempotency_key: str
    note: str = ""


@router.post("/splice/orders/{order_id}/inspect")
async def splice_inspect(order_id: int, body: SpliceInspectIn, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require_roles("inspector"))):
    try:
        result = await splice_service.inspect_order(
            db, order_id, passed=body.passed, idempotency_key=body.idempotency_key,
            note=body.note, user=user,
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class ShipIn(BaseModel):
    note: str = ""


@router.post("/splice/orders/{order_id}/ship")
async def splice_ship(order_id: int, body: ShipIn | None = None, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_roles("planner", "picker"))):
    try:
        result = await splice_service.ship_order(db, order_id, user=user, note=(body.note if body else ""))
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class SpliceCancelIn(BaseModel):
    reason: str = ""


@router.post("/splice/orders/{order_id}/cancel")
async def splice_cancel(order_id: int, body: SpliceCancelIn, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_roles("planner", "picker"))):
    try:
        result = await splice_service.cancel_order(db, order_id, reason=body.reason or "未说明原因", user=user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


class SpliceExpireIn(BaseModel):
    reason: str = "约定开工时刻已过，未领取"
    force: bool = False


@router.post("/splice/orders/{order_id}/expire")
async def splice_expire(order_id: int, body: SpliceExpireIn | None = None, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_roles("planner", "picker"))):
    try:
        result = await splice_service.expire_order(
            db, order_id, reason=(body.reason if body else "约定开工时刻已过，未领取"),
            user=user, force=bool(body and body.force),
        )
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result


@router.post("/splice/orders/{order_id}/demo-advance-cure")
async def splice_demo_advance_cure(order_id: int, db: AsyncSession = Depends(get_db),
                                   user: User = Depends(require_roles("planner", "joiner"))):
    try:
        result = await splice_service.demo_advance_cure(db, order_id, user=user)
        await db.commit()
    except DomainError as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    return result
