#!/usr/bin/env python3
"""Reproduce the splice example (1900+1200 vs 1600+1500 forbidden) through the live API.

Requires the backend running on :8000 with freshly seeded data
(./scripts/reset_db.sh then ./scripts/dev_backend.sh). Read-only except for creating
one requirement and evaluating arrangements; it does not create an order.
"""
import secrets
import sys

import httpx

B = "http://127.0.0.1:8000/api"


def login(u, p):
    return httpx.post(f"{B}/auth/login", json={"username": u, "password": p}).json()["token"]


pl = login("planner", "planner123")
H = {"Authorization": f"Bearer {pl}"}

inv = httpx.get(f"{B}/inventory/bars", headers=H).json()
by_tag = {b["tag"]: b for b in inv["bars"]}
need = ["S-Q235-1900-01", "S-Q235-1200-01", "S-Q235-1600-01", "S-Q235-1500-01"]
missing = [t for t in need if t not in by_tag]
if missing:
    print("缺少已验收短料：", ", ".join(missing))
    print("请先执行 ./scripts/reset_db.sh 并重启后端。")
    sys.exit(2)
if any(by_tag[t]["status"] != "available" for t in need[:2]):
    print("拼接例题所需的 1900/1200 短料当前已被占用，请先重置数据库。")
    sys.exit(2)

r = httpx.post(
    f"{B}/requirements",
    headers=H,
    json={"project": "拼接例题", "code": f"REQ-SPLICE-{secrets.token_hex(2).upper()}", "material": "Q235方钢",
          "lines": [{"length_mm": 3000, "quantity": 1, "grade": "A"}]},
)
if r.status_code != 200:
    print("create req:", r.status_code, r.text)
    sys.exit(1)
rid = r.json()["id"]


def show(label, segs):
    r = httpx.post(f"{B}/splice/evaluate", headers=H, json={
        "requirement_id": rid,
        "segment_bar_ids": [by_tag[t]["id"] for t in segs],
    })
    if r.status_code != 200:
        print(label, r.status_code, r.text)
        return
    e = r.json()
    print(f"\n== {label}: {' + '.join(segs)}")
    print(f"   成品净长 {e['net_length_mm']}mm / 目标 {e['target_net_length_mm']}mm  有效={e['valid']}")
    for j in e["joints"]:
        print(f"   接头 {j['start_mm']}–{j['end_mm']}mm（{j['width_mm']}mm） 落禁区={j['in_forbidden_zone']}")
    print(f"   接头数 {e['joint_count']} / 连接件数 {e['connector_count']} / 连接件 {e['connector'] and e['connector']['code']}")
    for i in e["issues"]:
        print("   ✗", i["message"])
    if e.get("swap_check"):
        s = e["swap_check"]
        print(f"   换序复核 {' + '.join(s['tags'])} → 接头 {s['joint_mm']} 有效={s['valid']}")
    ss = e["comparison"]["short_stock_route"]
    wb = e["comparison"]["whole_bar_route"]
    print(f"   拼接路线：0 完整长材占用 / 回用 {ss['short_stock_reused_mm']}mm / 固化 {ss['cure_minutes']} 分钟")
    if wb.get("best"):
        print(f"   整材路线：{wb['best']['tag']} 占用 {wb['whole_long_bar_occupied_mm']}mm，切 3000 余 {wb['offcut_mm']}mm，无固化")
    if e["suggestions"]:
        print("   可行候选：", "; ".join(" + ".join(x["tags"]) + f" 接头{tuple(x['joint_mm'])}" for x in e["suggestions"]))


show("例题（应通过）", ["S-Q235-1900-01", "S-Q235-1200-01"])
show("反例（接头落 1500–1600 禁区，应拒绝）", ["S-Q235-1600-01", "S-Q235-1500-01"])
print("\n结论：整材路线交付直接但占用 4000mm 完整长材；拼接路线回用 3100mm 短料，代价是 1 个连接件、"
      "30 分钟固化与接头验收。1600+1500 的接头落在禁接区，换序亦不可行，须重新取料后复核。")
