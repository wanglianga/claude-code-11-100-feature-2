"""Fictional inventory + demo accounts. Safe to run repeatedly."""
from __future__ import annotations

from sqlalchemy import select

from .db import SessionLocal
from .models import Bar, BarStatus, SpliceConnector, User
from .security import hash_password

DEMO_USERS = [
    ("planner", "项目负责人·李工", "planner", "planner123"),
    ("picker", "领料员·王师傅", "picker", "picker123"),
    ("picker2", "领料员·赵师傅", "picker", "picker123"),
    ("cutter", "锯切员·陈师傅", "cutter", "cutter123"),
    ("joiner", "拼接工·吴师傅", "joiner", "joiner123"),
    ("inspector", "余料/接头验收员·周工", "inspector", "inspector123"),
]

# tag, material, grade, nominal, measured, defect zones, location, note
DEMO_BARS = [
    # The worked example from the brief: 6000 x2 + 4000 x1, all grade A
    ("Y-A-6000-01", "Q235方钢", "A", 6000, 6000, [], "A-01-01", "同等级库存，例题原材"),
    ("Y-A-6000-02", "Q235方钢", "A", 6000, 6000, [], "A-01-02", "同等级库存，例题原材"),
    ("Y-A-4000-01", "Q235方钢", "A", 4000, 4000, [], "A-01-03", "同等级库存，例题原材"),
    # Extra stock for other scenarios
    ("Y-A-6000-03", "Q235方钢", "A", 6000, 5988, [], "A-01-04", "实测比标称短 12mm"),
    (
        "Y-A-6000-04",
        "Q235方钢",
        "A",
        6000,
        6000,
        [{"start_mm": 2490, "end_mm": 2690, "reason": "结疤锈蚀"}],
        "A-02-01",
        "禁切区 2490-2690mm，成品不得跨越",
    ),
    (
        "Y-A-8000-01",
        "Q235方钢",
        "A",
        8000,
        8000,
        [{"start_mm": 3980, "end_mm": 4080, "reason": "夹渣"}],
        "A-02-02",
        "禁切区 3980-4080mm",
    ),
    ("Y-B-6000-01", "Q235方钢", "B", 6000, 6000, [], "B-01-01", "降低等级，可替代 A 用于非受力件"),
    ("Y-B-5000-01", "Q235方钢", "B", 5000, 4990, [], "B-01-02", "实测 4990mm"),
    ("Y-C-6000-01", "Q235方钢", "C", 6000, 6000, [], "C-01-01", "最低等级"),
    ("Y-A-3000-01", "Q235方钢", "A", 3000, 3000, [], "A-01-05", "短料"),
    # Different material must not be mixed into a Q235 plan
    ("Y-A-6061-01", "6061铝管", "A", 6000, 6000, [], "L-01-01", "其他材质，排料不得混用"),
]

# 已验收短料（经余料验收或客户书面确认后才可进入拼接候选）。
# 原题例：1900 + 1200 搭接 100 = 3000，接头 1800–1900，避开 1400–1600 禁接区。
DEMO_SHORT_STOCK = [
    ("S-Q235-1900-01", "Q235方钢", "A", 1900, "RM-SPL-1900", "已验收短料：例题拼接首段"),
    ("S-Q235-1900-02", "Q235方钢", "A", 1900, "RM-SPL-1900B", "已验收短料：第二单争用同一长度演示"),
    ("S-Q235-1200-01", "Q235方钢", "A", 1200, "RM-SPL-1200", "已验收短料：例题拼接次段"),
    # 反例会用到：1600 + 1500，接头落在 1500–1600 禁接区，不得批准
    ("S-Q235-1600-01", "Q235方钢", "A", 1600, "RM-SPL-1600", "已验收短料：禁接区反例段"),
    ("S-Q235-1500-01", "Q235方钢", "A", 1500, "RM-SPL-1500", "已验收短料：禁接区反例段"),
    ("S-Q235-2000-01", "Q235方钢", "A", 2000, "RM-SPL-2000", "已验收短料：可换序候选"),
    ("S-Q235-1100-01", "Q235方钢", "A", 1100, "RM-SPL-1100", "已验收短料：可换序候选"),
]

DEMO_CONNECTORS = [
    ("CN-Q235-01", "Q235方钢", "搭接连接件 Q235", 40, "拼接用，按接头数 1:1 领用"),
    ("CN-6061-01", "6061铝管", "搭接连接件 6061", 20, "铝管专用；材质不匹配不得互换"),
]


async def seed_if_empty() -> None:
    async with SessionLocal() as db:
        users = (await db.scalars(select(User))).all()
        if not users:
            for username, display, role, pwd in DEMO_USERS:
                db.add(
                    User(
                        username=username,
                        display_name=display,
                        role=role,
                        password_hash=hash_password(pwd),
                    )
                )
        existing_tags = set((await db.scalars(select(Bar.tag))).all())
        for tag, material, grade, nominal, measured, zones, loc, note in DEMO_BARS:
            if tag in existing_tags:
                continue
            db.add(
                Bar(
                    tag=tag,
                    material=material,
                    grade=grade,
                    nominal_length_mm=nominal,
                    measured_length_mm=measured,
                    defect_zones=zones,
                    location=loc,
                    status=BarStatus.AVAILABLE,
                    note=note,
                )
            )
        for tag, material, grade, measured, source_code, note in DEMO_SHORT_STOCK:
            if tag in existing_tags:
                continue
            db.add(
                Bar(
                    tag=tag,
                    material=material,
                    grade=grade,
                    nominal_length_mm=measured,
                    measured_length_mm=measured,
                    defect_zones=[],
                    location="S-RM-01",
                    status=BarStatus.AVAILABLE,
                    short_stock_accepted=True,
                    note=f"{note}（来源 {source_code}，已验收，仅可拼接使用）",
                )
            )
        existing_connectors = set((await db.scalars(select(SpliceConnector.code))).all())
        for code, material, name, qty, note in DEMO_CONNECTORS:
            if code in existing_connectors:
                continue
            db.add(
                SpliceConnector(
                    code=code, material=material, name=name, unit_qty=qty, note=note,
                )
            )
        await db.commit()


if __name__ == "__main__":
    asyncio_run = __import__("asyncio").run
    asyncio_run(seed_if_empty())
    print("seed done")
