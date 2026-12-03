"""自测脚本：对运行中的服务跑改道、断路退单、并发送审等场景。

用法：python3 scripts/smoke_test.py [base_url]
默认 base_url = http://127.0.0.1:8000
注意：脚本假定服务用的是全新空库（获批批次为空）。
"""

import sys
import threading

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

passed = 0
failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {extra}")


def corridors_of(resp: dict) -> list[str]:
    return [s["corridor"] for s in (resp.get("path") or [])]


client = httpx.Client(base_url=BASE, timeout=10)

print("== 0. /docs 与布局 ==")
r = client.get("/docs")
check("GET /docs 返回 200（Swagger UI）", r.status_code == 200)
r = client.get("/layout")
layout = r.json()
check("GET /layout 返回 200", r.status_code == 200)
check("布局含入口 ENT", layout["entrance"] == "ENT")
check("布局含 4 个展区", len(layout["zones"]) == 4)
check("布局含 9 条双向过道", len(layout["corridors"]) == 9)

print("== 1. 无封道时的路线 ==")
r = client.get("/route", params={"zone_id": "C", "minute": 650})
body = r.json()
check("查询返回 200", r.status_code == 200)
check("展区C 10:50 开放", body["zone_open"] is True)
check("入口可达展区C", body["reachable"] is True)
check(
    "最短路过道为 C1->C9->C7",
    corridors_of(body) == ["C1", "C9", "C7"],
    f"实际: {corridors_of(body)}",
)

print("== 2. 申报封 C9（10:00-11:00）→ 获批，路线改道 ==")
r = client.post("/batches", json={
    "note": "换展：封备用通道C9",
    "closures": [{"corridor_id": "C9", "start_minute": 600, "end_minute": 660}],
})
check("封 C9 批次获批（201）", r.status_code == 201, r.text)
batch1 = r.json().get("batch_id")

r = client.get("/route", params={"zone_id": "C", "minute": 630})
body = r.json()
check("10:30 仍可达展区C", body["reachable"] is True)
check(
    "10:30 改道为 C1->C2->C3->C7",
    corridors_of(body) == ["C1", "C2", "C3", "C7"],
    f"实际: {corridors_of(body)}",
)
check("10:30 生效封道只有 C9", body["closed_corridors"] == ["C9"])

r = client.get("/route", params={"zone_id": "C", "minute": 700})
check(
    "11:40（封道结束后）恢复 C1->C9->C7",
    corridors_of(r.json()) == ["C1", "C9", "C7"],
    f"实际: {corridors_of(r.json())}",
)

print("== 3. 断路退单：与已获批封道叠加后展区走不通 ==")
r = client.post("/batches", json={
    "note": "封C3，与已批的C9封道叠加会断开J3",
    "closures": [{"corridor_id": "C3", "start_minute": 620, "end_minute": 700}],
})
check("整批退回（409）", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("指出最早走不通分钟 620", detail.get("earliest_blocked_minute") == 620,
      f"实际: {detail}")
check("受影响展区为 C", [z["id"] for z in detail.get("affected_zones", [])] == ["C"],
      f"实际: {detail}")

r = client.post("/batches", json={
    "note": "封C5，展区A唯一通道",
    "closures": [{"corridor_id": "C5", "start_minute": 600, "end_minute": 610}],
})
check("封唯一通道也退单（409）", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("最早走不通分钟 600、展区 A",
      detail.get("earliest_blocked_minute") == 600
      and [z["id"] for z in detail.get("affected_zones", [])] == ["A"],
      f"实际: {detail}")

print("== 4. 同时送审：各自合法、叠加断路的两个批次 ==")
# X 封 C3 11:40-12:40，Y 封 C9 同时段；各自单独都可达，叠加则 J3 断开。
results: dict[str, httpx.Response] = {}
barrier = threading.Barrier(2)


def submit(tag: str, payload: dict) -> None:
    barrier.wait()
    results[tag] = client.post("/batches", json=payload)


tx = threading.Thread(target=submit, args=("X", {
    "note": "并发批次X：封C3",
    "closures": [{"corridor_id": "C3", "start_minute": 700, "end_minute": 760}],
}))
ty = threading.Thread(target=submit, args=("Y", {
    "note": "并发批次Y：封C9",
    "closures": [{"corridor_id": "C9", "start_minute": 700, "end_minute": 760}],
}))
tx.start(); ty.start(); tx.join(); ty.join()
codes = sorted(results[t].status_code for t in ("X", "Y"))
check("恰好一个获批一个退回（201+409）", codes == [201, 409],
      f"实际: {[(t, results[t].status_code) for t in results]}")

print("== 5. 获批批次落库 ==")
r = client.get("/batches")
batches = r.json()["batches"]
check("GET /batches 返回 200", r.status_code == 200)
check("共 2 个获批批次（退单不入库）", len(batches) == 2,
      f"实际: {len(batches)}")
check("首个批次是封 C9", batches and batches[0]["closures"][0]["corridor_id"] == "C9")

print("== 6. 路线查询边界 ==")
r = client.get("/route", params={"zone_id": "A", "minute": 800})
body = r.json()
check("展区A 13:20 已闭馆（zone_open=false）", body["zone_open"] is False)
check("闭馆时物理上仍可达", body["reachable"] is True)
r = client.get("/route", params={"zone_id": "Z", "minute": 800})
check("未知展区返回 404", r.status_code == 404)
r = client.get("/route", params={"zone_id": "A", "minute": 1500})
check("分钟越界返回 422", r.status_code == 422)

print("== 7. 申报参数校验 ==")
r = client.post("/batches", json={
    "closures": [{"corridor_id": "C99", "start_minute": 600, "end_minute": 660}]})
check("未知过道返回 422", r.status_code == 422, r.text)
r = client.post("/batches", json={
    "closures": [{"corridor_id": "C2", "start_minute": 660, "end_minute": 600}]})
check("起止倒置返回 422", r.status_code == 422)
r = client.post("/batches", json={
    "closures": [{"corridor_id": "C2", "start_minute": 600, "end_minute": 1441}]})
check("结束分钟超 1440 返回 422", r.status_code == 422)
r = client.post("/batches", json={"closures": []})
check("空批次返回 422", r.status_code == 422)

print(f"\n结果：{passed} 通过，{failed} 失败")
sys.exit(1 if failed else 0)
