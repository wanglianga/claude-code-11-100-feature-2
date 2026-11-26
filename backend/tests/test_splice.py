"""拼接制造与固化验收的端到端场景测试。

覆盖题目要求：
* 1900+1200 搭接 3000、接头 1800–1900 避开禁区；整材路线对照（4000 切 3000 余 995）。
* 1600+1500 接头落 1500–1600 禁区 → 不得批准；换序/重新取料后复核。
* 获批/预留/已领/胶接四种状态；固化中抢发货被拒。
* 同一短料参加两份拼接：全有或全无锁定；预留 vs 临领两种协议。
* 重复胶接报工幂等；接头验收失败 → 质量结论 + 订单缺件；撤单只进成品处置。
* 每个成品可回查所有实际来源。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Bar, BarStatus, JointAllocation, Piece, SpliceOrder, SpliceStatus

pytestmark = pytest.mark.asyncio

S1900 = "S-Q235-1900-01"
S1900B = "S-Q235-1900-02"
S1200 = "S-Q235-1200-01"
S1600 = "S-Q235-1600-01"
S1500 = "S-Q235-1500-01"
S2000 = "S-Q235-2000-01"
S1100 = "S-Q235-1100-01"


def H(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def bar_id(tag: str) -> int:
    async with SessionLocal() as db:
        bar = await db.scalar(select(Bar).where(Bar.tag == tag))
        assert bar is not None, tag
        return bar.id


async def make_requirement(client, tokens, code, lines=None, project="拼接测试项目"):
    lines = lines or [{"length_mm": 3000, "quantity": 1, "grade": "A"}]
    r = await client.post(
        "/api/requirements",
        headers=H(tokens["planner"]),
        json={"project": project, "code": code, "material": "Q235方钢", "lines": lines},
    )
    assert r.status_code == 200, r.text
    return r.json()


async def evaluate(client, tokens, segment_tags, *, requirement_id=None, net_lengths=None,
                   connector_material=None):
    ids = [await bar_id(t) for t in segment_tags]
    body = {"segment_bar_ids": ids, "segment_net_lengths": net_lengths}
    if requirement_id:
        body["requirement_id"] = requirement_id
    if connector_material:
        body["connector_material"] = connector_material
    r = await client.post("/api/splice/evaluate", headers=H(tokens["planner"]), json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def create_order(client, tokens, req_id, segment_tags, *, policy="approval_reserve",
                       planned_start_at=None, accept=True, connector_material=None):
    ids = [await bar_id(t) for t in segment_tags]
    body = {
        "requirement_id": req_id,
        "segment_bar_ids": ids,
        "commitment_policy": policy,
        "customer_accepted_joint_look": accept,
        "customer_accept_note": "客户已确认有接头的外观（书面）",
        "connector_material": connector_material,
    }
    if planned_start_at:
        body["planned_start_at"] = planned_start_at
    return await client.post("/api/splice/orders", headers=H(tokens["planner"]), json=body)


async def approve(client, tokens, order_id):
    return await client.post(f"/api/splice/orders/{order_id}/approve", headers=H(tokens["planner"]))


async def pick(client, tokens, order_id):
    return await client.post(f"/api/splice/orders/{order_id}/pick", headers=H(tokens["picker"]))


async def glue(client, tokens, order_id, key="GLUE-1"):
    return await client.post(f"/api/splice/orders/{order_id}/glue", headers=H(tokens["joiner"]),
                             json={"idempotency_key": key})


async def inspect(client, tokens, order_id, passed=True, key="INSP-1"):
    return await client.post(f"/api/splice/orders/{order_id}/inspect", headers=H(tokens["inspector"]),
                             json={"passed": passed, "idempotency_key": key, "note": "接头外观检查"})


async def ship(client, tokens, order_id):
    return await client.post(f"/api/splice/orders/{order_id}/ship", headers=H(tokens["planner"]), json={})


async def force_cure_done(order_id: int):
    """模拟时间流逝：把固化完成时刻改到过去（测试不能真等 30 分钟）。"""
    async with SessionLocal() as db:
        order = await db.get(SpliceOrder, order_id)
        order.cure_done_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()


async def order_state(client, tokens, order_id):
    r = await client.get(f"/api/splice/orders/{order_id}", headers=H(tokens["planner"]))
    assert r.status_code == 200, r.text
    return r.json()


async def inventory(client, tokens):
    return (await client.get("/api/inventory/bars", headers=H(tokens["planner"]))).json()


def bar_by_tag(inv, tag):
    return next(b for b in inv["bars"] if b["tag"] == tag)


# ---------------------------------------------------------------- worked example


async def test_worked_example_1900_1200_and_whole_bar_comparison(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-EX")
    ev = await evaluate(client, tokens, [S1900, S1200], requirement_id=req["id"])

    assert ev["valid"] is True, ev["issues"]
    assert ev["net_length_mm"] == 3000
    assert ev["joint_count"] == 1 and ev["connector_count"] == 1
    joint = ev["joints"][0]
    assert (joint["start_mm"], joint["end_mm"]) == (1800, 1900)
    assert joint["in_forbidden_zone"] is False
    assert ev["connector"]["material"] == "Q235方钢"
    assert ev["connector"]["available_qty"] >= 1

    # 不是“库存长度相加”：成品净长 = 1900 + 1200 - 100 搭接 = 3000
    assert [s["net_length_mm"] for s in ev["segments"]] == [1900, 1200]
    assert ev["segments"][1]["lap_from_previous_mm"] == 100

    # 整材路线对照：以最短完整长材为准（示例 4000 切 3000 余 995，按 5mm 锯缝）
    whole = ev["comparison"]["whole_bar_route"]
    best = whole["best"]
    assert best["tag"] in ("Y-A-4000-01", "Y-A-3000-01")
    assert best["offcut_mm"] == best["measured_length_mm"] - 3000 - 5
    assert whole["cure_minutes"] == 0 and whole["joint_count"] == 0
    # 4000mm 完整原材的明确对照：切出 3000 后余 995mm
    y4000 = next(w for w in ev["whole_bar_alternatives"] if w["tag"] == "Y-A-4000-01")
    assert y4000["offcut_mm"] == 995
    assert y4000["whole_bar_occupied_mm"] == 4000
    assert y4000["offcut_meets_remnant_threshold"] is False
    # 拼接路线对照：回用短料，0 完整长材占用，有固化与接头验收
    sp = ev["comparison"]["short_stock_route"]
    assert sp["whole_long_bar_occupied_mm"] == 0
    assert sp["short_stock_reused_mm"] == 3100
    assert sp["cure_minutes"] == 30
    assert "固化" in sp["earliest_ship"]
    assert "拼接证据" in sp["evidence"]


async def test_whole_bar_route_is_existing_capability_for_3000(client, tokens):
    """整材路线仍由原有排料能力完成（不经过拼接）。"""
    req = await make_requirement(client, tokens, "REQ-WB-3000")
    r = await client.post(f"/api/requirements/{req['id']}/plans", headers=H(tokens["planner"]),
                          json={"bar_tags": ["Y-A-4000-01"]})
    assert r.status_code == 200, r.text
    plan = r.json()["plans"][0]
    cuts = [s for s in plan["bars"][0]["segments"] if s["type"] == "cut"]
    assert len(cuts) == 1 and cuts[0]["length_mm"] == 3000
    offcut = [s for s in plan["bars"][0]["segments"] if s["type"] == "offcut"]
    assert offcut and offcut[0]["length_mm"] == 995


# --------------------------------------------------------- forbidden joint zone


async def test_1600_1500_joint_falls_in_forbidden_zone_cannot_approve(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-BAD")
    ev = await evaluate(client, tokens, [S1600, S1500], requirement_id=req["id"])
    assert ev["valid"] is False
    codes = {i["code"] for i in ev["issues"]}
    assert "joint_in_forbidden_zone" in codes
    assert ev["joints"][0]["start_mm"] == 1500 and ev["joints"][0]["end_mm"] == 1600
    # 换序复核：1500+1600 接头 1400–1500，同样落在 1400–1600 禁区
    swap = ev["swap_check"]
    assert swap is not None and swap["valid"] is False
    assert swap["joint_mm"] == [1400, 1500]

    # 直接生成工单被拒绝，且不留下任何记录
    created = await create_order(client, tokens, req["id"], [S1600, S1500])
    assert created.status_code == 409, created.text
    detail = created.json()["detail"]
    assert detail["code"] == "invalid_splice_arrangement"
    assert any(i["code"] == "joint_in_forbidden_zone" for i in detail["issues"])
    assert detail["swap_check"]["valid"] is False


async def test_reorder_or_requisition_then_recheck(client, tokens):
    """1600/1500 不得批准；换成 2000+1100（接头 1900–2000）后可复核通过。"""
    req = await make_requirement(client, tokens, "REQ-SPL-RECHECK")
    ev_bad = await evaluate(client, tokens, [S1600, S1500], requirement_id=req["id"])
    assert ev_bad["valid"] is False

    # 重新取料后复核
    ev_ok = await evaluate(client, tokens, [S2000, S1100], requirement_id=req["id"])
    assert ev_ok["valid"] is True, ev_ok["issues"]
    assert ev_ok["joints"][0]["start_mm"] == 1900
    assert ev_ok["joints"][0]["end_mm"] == 2000

    created = await create_order(client, tokens, req["id"], [S2000, S1100])
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "draft"


async def test_segment_below_min_and_net_length_must_match(client, tokens):
    # 1100 + 2000 = 3000 ok；若把 1900 改成 500 就不足 600
    req = await make_requirement(client, tokens, "REQ-SPL-MIN")
    ids = [await bar_id(S1900), await bar_id(S1200)]
    r = await client.post("/api/splice/evaluate", headers=H(tokens["planner"]), json={
        "requirement_id": req["id"], "segment_bar_ids": ids, "segment_net_lengths": [500, 2600],
    })
    body = r.json()
    assert any(i["code"] in ("segment_too_short", "net_length_mismatch") for i in body["issues"])
    assert body["valid"] is False


# ------------------------------------------------- customer acceptance & create


async def test_customer_must_accept_joint_look_before_order(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-ACCEPT")
    r = await create_order(client, tokens, req["id"], [S1900, S1200], accept=False)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "customer_not_accepted"
    # 未确认外观时无任何工单
    orders_resp = await client.get(
        f"/api/splice/orders?requirement_id={req['id']}", headers=H(tokens["planner"])
    )
    orders = orders_resp.json()["orders"]
    assert orders == []


# ------------------------------------------- lifecycle: approved/reserved/picked/glued


async def test_four_states_and_cure_guard(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-LIFE")
    created = await create_order(client, tokens, req["id"], [S1900, S1200], policy="approval_reserve")
    assert created.status_code == 200, created.text
    order = created.json()
    oid = order["id"]
    assert order["status"] == "draft"

    # 胶接前不能胶接/领取
    assert (await glue(client, tokens, oid)).status_code == 409
    assert (await pick(client, tokens, oid)).status_code == 409  # 需先预留

    # 批准 → 预留（一次锁定全部短料 + 连接件）
    appr = await approve(client, tokens, oid)
    assert appr.status_code == 200, appr.text
    st = await order_state(client, tokens, oid)
    assert st["status"] == "reserved"
    assert st["lifecycle"]["approved"] and st["lifecycle"]["reserved"]
    assert len(st["allocations"]) == 3  # 两根短料 + 1 连接件
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S1900)["status"] == "reserved"
    assert bar_by_tag(inv, S1200)["status"] == "reserved"
    catalog = (await client.get("/api/splice/catalog", headers=H(tokens["planner"]))).json()
    q235 = next(c for c in catalog["connectors"] if c["material"] == "Q235方钢")
    assert q235["reserved_qty"] >= 1

    # 领取 → picked
    pk = await pick(client, tokens, oid)
    assert pk.status_code == 200, pk.text
    st = await order_state(client, tokens, oid)
    assert st["status"] == "picked" and st["lifecycle"]["picked"]

    # 胶接 → glued，开始 30 分钟固化
    gl = await glue(client, tokens, oid, key="GLUE-LIFE")
    assert gl.status_code == 200, gl.text
    assert gl.json()["cure_minutes"] == 30
    st = await order_state(client, tokens, oid)
    assert st["status"] == "glued" and st["lifecycle"]["glued"]
    assert st["lifecycle"]["cure_done"] is False
    assert st["timing"]["cure_remaining_seconds"] > 0

    # 固化中抢发货 → 拒绝
    sh = await ship(client, tokens, oid)
    assert sh.status_code == 409, sh.text
    assert sh.json()["detail"]["code"] == "cure_not_done"

    # 固化中验收 → 拒绝
    ins = await inspect(client, tokens, oid)
    assert ins.status_code == 409
    assert ins.json()["detail"]["code"] == "cure_not_done"

    # 固化完成（模拟时间流逝）→ 验收通过 → 发货
    await force_cure_done(oid)
    ins2 = await inspect(client, tokens, oid, passed=True, key="INSP-LIFE")
    assert ins2.status_code == 200, ins2.text
    assert ins2.json()["passed"] is True
    piece = ins2.json()["piece"]
    assert piece["length_mm"] == 3000 and piece["status"] == "cut"
    st = await order_state(client, tokens, oid)
    assert st["status"] == "inspection_passed"
    assert st["lifecycle"]["cure_done"] and st["lifecycle"]["inspection_passed"]
    assert st["piece_id"] == piece["id"]

    sh2 = await ship(client, tokens, oid)
    assert sh2.status_code == 200, sh2.text
    st = await order_state(client, tokens, oid)
    assert st["status"] == "shipped" and st["lifecycle"]["shipped"]

    # 成品可回查全部实际来源：两段短料 + 连接件 + 接头
    assert [s["tag"] for s in st["segments"]] == [S1900, S1200]
    assert st["joints"][0]["start_mm"] == 1800 and st["joints"][0]["end_mm"] == 1900
    alloc = {a["kind"]: a for a in st["allocations"]}
    assert alloc["short_bar"]["bar_tag"] in (S1900, S1200)
    assert alloc["connector"]["quantity"] == 1
    assert st["evidence"]["glue"]["cure_minutes"] == 30
    assert st["evidence"]["inspection"]["passed"] is True
    assert st["evidence"]["piece"]["id"] == piece["id"]

    # 需求进度：拼接件按实际成品计入（已切出，待签收）
    req_state_resp = await client.get(
        f"/api/requirements/{req['id']}", headers=H(tokens["planner"])
    )
    req_state = req_state_resp.json()
    assert any(p["length_mm"] == 3000 and p["status"] == "cut" for p in req_state["pieces"])
    assert req_state["progress"]["total_cut"] == 1


async def test_duplicate_glue_report_idempotent(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-DUP")
    oid = (await create_order(client, tokens, req["id"], [S1900, S1200])).json()["id"]
    await approve(client, tokens, oid)
    await pick(client, tokens, oid)
    g1 = await glue(client, tokens, oid, key="GLUE-DUP")
    assert g1.status_code == 200 and g1.json()["duplicate"] is False
    g2 = await glue(client, tokens, oid, key="GLUE-DUP")
    assert g2.status_code == 200 and g2.json()["duplicate"] is True
    g3 = await glue(client, tokens, oid, key="GLUE-DUP-2")
    assert g3.status_code == 409 and g3.json()["detail"]["code"] == "already_glued"


# ---------------------------------------------- all-or-nothing material locking


async def test_same_short_stock_two_orders_no_half_ticket(client, tokens):
    # 两个不同需求，两者都选同一根 1900 短料
    req_a = await make_requirement(client, tokens, "REQ-SPL-A")
    req_b = await make_requirement(client, tokens, "REQ-SPL-B")

    a = (await create_order(client, tokens, req_a["id"], [S1900, S1200], policy="approval_reserve")).json()
    b = (await create_order(client, tokens, req_b["id"], [S1900, S1200], policy="approval_reserve")).json()

    appr_a = await approve(client, tokens, a["id"])
    assert appr_a.status_code == 200, appr_a.text

    appr_b = await approve(client, tokens, b["id"])
    assert appr_b.status_code == 409, appr_b.text
    detail = appr_b.json()["detail"]
    assert detail["code"] == "material_unavailable"
    assert any(c.get("tag") == S1900 for c in detail["conflicts"])

    # 不留下半份有效工单：B 仍是草稿，无预留记录，短料仍只有 A 持有
    st_b = await order_state(client, tokens, b["id"])
    assert st_b["status"] == "draft"
    assert st_b["allocations"] == []
    assert st_b["lifecycle"]["reserved"] is False
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S1900)["status"] == "reserved"

    # B 改用另一组完全未占用的短料（2000 + 1100）后重新批准
    revised = await client.post(f"/api/splice/orders/{b['id']}/revise",
                                headers=H(tokens["planner"]),
                                json={"segment_bar_ids": [await bar_id(S2000), await bar_id(S1100)]})
    assert revised.status_code == 200, revised.text
    appr_b2 = await approve(client, tokens, b["id"])
    assert appr_b2.status_code == 200, appr_b2.text


async def test_reserve_vs_allot_on_pick_protocols(client, tokens):
    """同一 09:00 批准 / 09:30 计划领取场景，两种协议的可见差异。"""
    req_a = await make_requirement(client, tokens, "REQ-POL-A")
    req_b = await make_requirement(client, tokens, "REQ-POL-B")

    # ---- 协议一：获批即预留
    a = (await create_order(client, tokens, req_a["id"], [S1900, S1200],
                            policy="approval_reserve")).json()
    ok = await approve(client, tokens, a["id"])
    assert ok.status_code == 200
    st_a = await order_state(client, tokens, a["id"])
    assert st_a["status"] == "reserved"
    # 第二单（临领策略）在领取时才锁定，能用同一短料创建方案（不占料）
    b = (await create_order(client, tokens, req_b["id"], [S1900, S1200],
                            policy="allot_on_pick")).json()
    assert (await approve(client, tokens, b["id"])).status_code == 200
    st_b = await order_state(client, tokens, b["id"])
    assert st_b["status"] == "approved" and len(st_b["allocations"]) == 0
    # 领取时才发现短料被 A 预留 → 整体失败，仍无半份有效预留
    pk_b = await pick(client, tokens, b["id"])
    assert pk_b.status_code == 409
    assert pk_b.json()["detail"]["code"] == "material_unavailable"
    st_b = await order_state(client, tokens, b["id"])
    assert st_b["status"] == "approved" and st_b["allocations"] == []
    # 原单 A 保住（仍保留预留）
    assert (await order_state(client, tokens, a["id"]))["status"] == "reserved"


async def test_allot_on_pick_lets_second_order_take_material_first(client, tokens):
    """临领策略：获批不占料，第二单可先完成；原单领取失败后须重选物料再批准。"""
    req_a = await make_requirement(client, tokens, "REQ-POL2-A")
    req_b = await make_requirement(client, tokens, "REQ-POL2-B")

    a = (await create_order(client, tokens, req_a["id"], [S1900, S1200],
                            policy="allot_on_pick")).json()
    b = (await create_order(client, tokens, req_b["id"], [S1900, S1200],
                            policy="allot_on_pick")).json()
    assert (await approve(client, tokens, a["id"])).status_code == 200
    assert (await approve(client, tokens, b["id"])).status_code == 200

    # 第二单先领取并完成（可先完成第二单）
    pk_b = await pick(client, tokens, b["id"])
    assert pk_b.status_code == 200, pk_b.text
    await glue(client, tokens, b["id"], key="GLUE-B")
    await force_cure_done(b["id"])
    ins_b = await inspect(client, tokens, b["id"], key="INSP-B")
    assert ins_b.status_code == 200

    # 原单 09:30 领取失败：同一短料已被先用
    pk_a = await pick(client, tokens, a["id"])
    assert pk_a.status_code == 409
    assert pk_a.json()["detail"]["code"] == "material_unavailable"
    st_a = await order_state(client, tokens, a["id"])
    assert st_a["status"] == "approved" and st_a["allocations"] == []

    # 原单重选物料（另一组 2000 + 1100）后复核并重新批准，然后可领取
    revised = await client.post(f"/api/splice/orders/{a['id']}/revise",
                                headers=H(tokens["planner"]),
                                json={"segment_bar_ids": [await bar_id(S2000), await bar_id(S1100)]})
    assert revised.status_code == 200, revised.text
    appr2 = await client.post(f"/api/splice/orders/{a['id']}/approve", headers=H(tokens["planner"]))
    assert appr2.status_code == 200, appr2.text
    assert (await pick(client, tokens, a["id"])).status_code == 200


# ------------------------------------------------------- inspection failure


async def test_inspection_failure_keeps_order_short_and_disposes(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-FAIL")
    oid = (await create_order(client, tokens, req["id"], [S1900, S1200])).json()["id"]
    await approve(client, tokens, oid)
    await pick(client, tokens, oid)
    await glue(client, tokens, oid, key="GLUE-FAIL")
    await force_cure_done(oid)

    ins = await inspect(client, tokens, oid, passed=False, key="INSP-FAIL")
    assert ins.status_code == 200, ins.text
    assert ins.json()["passed"] is False
    assert "成品处置" in ins.json()["disposition"]

    st = await order_state(client, tokens, oid)
    assert st["status"] == "inspection_failed"
    assert st["piece_id"] is None
    assert st["evidence"]["inspection"]["passed"] is False

    # 已用短料不归还为未用库存
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S1900)["status"] == "consumed"
    assert bar_by_tag(inv, S1200)["status"] == "consumed"

    # 质量结论 + 订单缺件：生成补做任务；需求进度仍显示缺件
    tasks = (await client.get("/api/rework-tasks", headers=H(tokens["planner"]))).json()["tasks"]
    assert any(t["reason"] == "splice_inspect_fail" and t["requirement_id"] == req["id"] for t in tasks)
    req_state = (await client.get(f"/api/requirements/{req['id']}", headers=H(tokens["planner"]))).json()
    assert req_state["progress"]["total_cut"] == 0
    assert req_state["progress"]["total_missing"] == 1

    # 失败不能重复验收通过
    again = await inspect(client, tokens, oid, passed=True, key="INSP-FAIL-2")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "already_failed"

    # 撤单只能进入成品处置
    cancel = await client.post(f"/api/splice/orders/{oid}/cancel", headers=H(tokens["planner"]),
                               json={"reason": "客户退单"})
    assert cancel.status_code == 200
    assert "成品处置" in cancel.json()["disposition"]
    assert cancel.json()["released_bars"] == []
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S1900)["status"] == "consumed"


async def test_cancel_after_glue_does_not_return_short_stock(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-CXL")
    oid = (await create_order(client, tokens, req["id"], [S1900, S1200])).json()["id"]
    await approve(client, tokens, oid)
    await pick(client, tokens, oid)
    await glue(client, tokens, oid, key="GLUE-CXL")

    cancel = await client.post(f"/api/splice/orders/{oid}/cancel", headers=H(tokens["planner"]),
                               json={"reason": "客户撤单"})
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["released_bars"] == []
    assert "不得自动归还" in cancel.json()["note"] or "成品处置" in cancel.json()["note"]
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S1900)["status"] == "consumed"
    assert bar_by_tag(inv, S1200)["status"] == "consumed"


async def test_cancel_before_glue_releases_materials(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-CXL2")
    oid = (await create_order(client, tokens, req["id"], [S2000, S1100])).json()["id"]
    await approve(client, tokens, oid)
    cancel = await client.post(f"/api/splice/orders/{oid}/cancel", headers=H(tokens["planner"]),
                               json={"reason": "客户撤单"})
    assert cancel.status_code == 200, cancel.text
    assert sorted(cancel.json()["released_bars"]) == sorted([S2000, S1100])
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S2000)["status"] == "available"
    assert bar_by_tag(inv, S1100)["status"] == "available"


# ---------------------------------------------------------- reserve expiry


async def test_reservation_expiry_releases_and_notifies_reschedule(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-EXP")
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    oid = (await create_order(client, tokens, req["id"], [S2000, S1100],
                              planned_start_at=start.isoformat())).json()["id"]
    assert (await approve(client, tokens, oid)).status_code == 200
    st = await order_state(client, tokens, oid)
    assert st["status"] == "reserved"

    # 未到约定时刻不能按逾期释放
    early = await client.post(f"/api/splice/orders/{oid}/expire", headers=H(tokens["planner"]),
                              json={"reason": "提前释放"})
    assert early.status_code == 409 and early.json()["detail"]["code"] == "deadline_not_reached"

    # 逾期（模拟时间/强制）→ 释放未领部分并生成重排任务
    expired = await client.post(f"/api/splice/orders/{oid}/expire", headers=H(tokens["planner"]),
                                json={"reason": "约定开工时刻已过", "force": True})
    assert expired.status_code == 200, expired.text
    assert sorted(expired.json()["released_bars"]) == sorted([S2000, S1100])
    st = await order_state(client, tokens, oid)
    assert st["status"] == "expired" and st["lifecycle"]["expired"]
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S2000)["status"] == "available"
    tasks = (await client.get("/api/rework-tasks", headers=H(tokens["planner"]))).json()["tasks"]
    assert any(t["reason"] == "splice_reschedule" and t["requirement_id"] == req["id"] for t in tasks)


async def test_candidate_invalid_does_not_cancel_glued_product(client, tokens):
    """候选失效（预留被第二单争用）不等于撤销已胶成品。"""
    req_a = await make_requirement(client, tokens, "REQ-SPL-KEEP-A")
    req_b = await make_requirement(client, tokens, "REQ-SPL-KEEP-B")
    a = (await create_order(client, tokens, req_a["id"], [S2000, S1100],
                            policy="allot_on_pick")).json()
    b = (await create_order(client, tokens, req_b["id"], [S2000, S1100],
                            policy="allot_on_pick")).json()
    await approve(client, tokens, b["id"])
    await pick(client, tokens, b["id"])
    await glue(client, tokens, b["id"], key="GLUE-KEEP")
    await force_cure_done(b["id"])
    assert (await inspect(client, tokens, b["id"], key="INSP-KEEP")).status_code == 200

    # A 领取失败（候选失效）→ 不能按逾期释放它，更不能撤销 B 的成品
    await approve(client, tokens, a["id"])
    pk_a = await pick(client, tokens, a["id"])
    assert pk_a.status_code == 409
    expire_a = await client.post(f"/api/splice/orders/{a['id']}/expire",
                                 headers=H(tokens["planner"]), json={"reason": "候选失效"})
    assert expire_a.status_code == 200
    st_b = await order_state(client, tokens, b["id"])
    assert st_b["status"] == "inspection_passed"
    assert st_b["piece_id"] is not None
    # 已胶成品不能被逾期释放
    expire_b = await client.post(f"/api/splice/orders/{b['id']}/expire",
                                 headers=H(tokens["planner"]), json={"reason": "逾期", "force": True})
    assert expire_b.status_code == 409 and expire_b.json()["detail"]["code"] == "already_glued"


# ------------------------------------------------- connector matching & shortage


async def test_connector_material_must_match(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-CONN")
    ev = await evaluate(client, tokens, [S1900, S1200], requirement_id=req["id"],
                        connector_material="6061铝管")
    codes = {i["code"] for i in ev["issues"]}
    assert "connector_material_mismatch" in codes
    assert ev["valid"] is False
    r = await create_order(client, tokens, req["id"], [S1900, S1200], connector_material="6061铝管")
    assert r.status_code == 409


async def test_connector_shortage_blocks_reservation_atomically(client, tokens):
    # 先建单（连接件尚足），批准前把 Q235 连接件可用数压到 0
    from app.models import SpliceConnector

    req = await make_requirement(client, tokens, "REQ-SPL-CONNSHORT")
    oid = (await create_order(client, tokens, req["id"], [S2000, S1100])).json()["id"]
    async with SessionLocal() as db:
        conn = await db.scalar(select(SpliceConnector).where(SpliceConnector.material == "Q235方钢"))
        conn.unit_qty = conn.reserved_qty + conn.consumed_qty
        await db.commit()
    r = await approve(client, tokens, oid)
    assert r.status_code == 409
    assert any(c.get("connector") for c in r.json()["detail"]["conflicts"])
    st = await order_state(client, tokens, oid)
    assert st["status"] == "draft" and st["allocations"] == []
    inv = await inventory(client, tokens)
    assert bar_by_tag(inv, S2000)["status"] == "available"


# ------------------------------------------------------- splice from remnant acceptance


async def test_accepted_remnant_becomes_splice_candidate(client, tokens):
    """只有验收合格的余料才成为已验收短料（进入拼接候选）。"""
    async with SessionLocal() as db:
        bar = await db.scalar(select(Bar).where(Bar.tag == "Y-A-6000-01"))
        assert bar.short_stock_accepted is False
    catalog = (await client.get("/api/splice/catalog", headers=H(tokens["planner"]))).json()
    tags = {s["tag"] for s in catalog["short_stock"]}
    # 完整整材不进入短料候选
    assert "Y-A-6000-01" not in tags
    # 种子短料在候选里
    assert S1900 in tags and S1200 in tags
    assert catalog["short_stock"] and all(s["status"] == "available" for s in catalog["short_stock"])


# ---------------------------------------------------- geometry & validation units


async def test_geometry_math_unit():
    from app.services.splice import compute_geometry

    ok = compute_geometry([
        {"bar_id": 1, "tag": "A", "measured_length_mm": 1900, "net_length_mm": 1900},
        {"bar_id": 2, "tag": "B", "measured_length_mm": 1200, "net_length_mm": 1200},
    ])
    assert ok["valid"] and ok["net_length_mm"] == 3000
    assert [(j["start_mm"], j["end_mm"]) for j in ok["joints"]] == [(1800, 1900)]

    bad = compute_geometry([
        {"bar_id": 1, "tag": "A", "measured_length_mm": 1600, "net_length_mm": 1600},
        {"bar_id": 2, "tag": "B", "measured_length_mm": 1500, "net_length_mm": 1500},
    ])
    assert not bad["valid"]
    assert any(i["code"] == "joint_in_forbidden_zone" for i in bad["issues"])

    short = compute_geometry([
        {"bar_id": 1, "tag": "A", "measured_length_mm": 500, "net_length_mm": 500},
        {"bar_id": 2, "tag": "B", "measured_length_mm": 2600, "net_length_mm": 2600},
    ])
    assert any(i["code"] in ("segment_too_short", "net_length_mismatch", "bad_lap") for i in short["issues"])


async def test_evaluate_arrangement_valid_ignores_busy_stock_but_blocks_bad_material(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-AV")
    # 占住 1900 短料，让它在评估中显示 stock_unavailable
    a = (await create_order(client, tokens, req["id"], [S1900, S1200], policy="approval_reserve")).json()
    assert (await approve(client, tokens, a["id"])).status_code == 200
    ev = await evaluate(client, tokens, [S1900, S1200], requirement_id=req["id"])
    codes = {i["code"] for i in ev["issues"]}
    assert "stock_unavailable" in codes
    assert ev["arrangement_valid"] is True   # 几何层面成立
    assert ev["valid"] is False              # 当下无料
    assert ev["comparison"]["short_stock_route"]["feasible"] is True
    assert ev["comparison"]["short_stock_route"]["material_ready_now"] is False

    # 连接件材质不匹配属于阻塞项（牵连规则，不是“暂缺料”）
    bad = await evaluate(client, tokens, [S2000, S1100], requirement_id=req["id"],
                        connector_material="6061铝管")
    assert bad["arrangement_valid"] is False


async def test_default_commitment_policy_from_config(client, tokens):
    req = await make_requirement(client, tokens, "REQ-SPL-DEFPOL")
    ids = [await bar_id(S2000), await bar_id(S1100)]
    r = await client.post("/api/splice/orders", headers=H(tokens["planner"]), json={
        "requirement_id": req["id"],
        "segment_bar_ids": ids,
        "customer_accepted_joint_look": True,
        "customer_accept_note": "客户已确认外观",
    })
    assert r.status_code == 200, r.text
    assert r.json()["commitment"]["policy"] == "approval_reserve"  # CUTPLAN_SPLICE_DEFAULT_COMMITMENT 默认


async def test_planner_can_trim_segment_net_length(client, tokens):
    """工艺员可选择比实测更短的段净长（裁短位置），只要净长合计−搭接=3000 且接头避开禁区。"""
    req = await make_requirement(client, tokens, "REQ-SPL-TRIM")
    # 把 2000 短料裁到 1900，与 1200 拼 = 1900+1200-100=3000，接头 1800–1900
    ev = await evaluate(client, tokens, [S2000, S1200], requirement_id=req["id"],
                        net_lengths=[1900, 1200])
    assert ev["valid"] is True, ev["issues"]
    assert [s["net_length_mm"] for s in ev["segments"]] == [1900, 1200]
    assert ev["segments"][0]["trim_mm"] == 100   # 2000 - 1900 裁短
    assert (ev["joints"][0]["start_mm"], ev["joints"][0]["end_mm"]) == (1800, 1900)

    # 裁短到 1000 + 1200 = 2100 不符，被拒
    ev2 = await evaluate(client, tokens, [S2000, S1200], requirement_id=req["id"],
                         net_lengths=[1000, 1200])
    assert ev2["valid"] is False
    assert any(i["code"] == "net_length_mismatch" for i in ev2["issues"])
