"""停工预案 API 自测脚本：重叠封道求最少停工、新审批致预案失效、无解退案、
编号取回与可用性复核、参数校验与兼容别名。

用法：python3 scripts/stop_plan_test.py [base_url]
默认 base_url = http://127.0.0.1:8000
注意：脚本假定服务用的是全新空库（获批批次与预案均为空），
请用空 DB_PATH 启动服务后再跑（与 smoke_test.py 同样的前提）。
"""

import sys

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


client = httpx.Client(base_url=BASE, timeout=15)

print("== 0. 前提：空库 + 新接口注册到 /docs ==")
r = client.get("/batches")
check("GET /batches 返回 200", r.status_code == 200, r.text)
existing = r.json().get("batches", [])
check(
    "数据库为空（本脚本需要全新空库）",
    len(existing) == 0,
    f"已有 {len(existing)} 个批次，请用空 DB_PATH 重启服务",
)
if existing:
    sys.exit(2)

r = client.get("/docs")
check("GET /docs 返回 200（Swagger UI）", r.status_code == 200)
spec = client.get("/openapi.json").json()
paths = spec.get("paths", {})
check("OpenAPI 注册 POST /stop-plans", "/stop-plans" in paths and "post" in paths["/stop-plans"])
check("OpenAPI 注册 GET /stop-plans", "/stop-plans" in paths and "get" in paths["/stop-plans"])
check("OpenAPI 注册 GET /stop-plans/{plan_id}", "/stop-plans/{plan_id}" in paths)

print("== 1. 搭建获批批次：C9 同过道重叠封道 + 时段外无关批次 ==")


def submit_batch(note: str, closures: list[dict]) -> int:
    r = client.post("/batches", json={"note": note, "closures": closures})
    check(f"批次获批：{note}", r.status_code == 201, r.text)
    return r.json()["batch_id"]


b1 = submit_batch(
    "演练队1：封备用通道C9 10:00-12:00",
    [{"corridor_id": "C9", "start_minute": 600, "end_minute": 720}],
)
b2 = submit_batch(
    "演练队2：与队1重叠封C9 10:30-11:30",
    [{"corridor_id": "C9", "start_minute": 630, "end_minute": 690}],
)
b3 = submit_batch(
    "无关队3：演练时段外封C2 13:20-15:00",
    [{"corridor_id": "C2", "start_minute": 800, "end_minute": 900}],
)
check("三个批次编号递增", b1 < b2 < b3, f"ids={b1},{b2},{b3}")

batches = client.get("/batches").json()["batches"]
c9_rows = [
    (b["id"], c["start_minute"], c["end_minute"])
    for b in batches
    for c in b["closures"]
    if c["corridor_id"] == "C9"
]
check("C9 上确有两条重叠封道记录（重叠封道场景）", len(c9_rows) == 2, str(c9_rows))

print("== 2. 核心场景：模拟故障 C3（10:00-12:00），候选三队 → 最少停 {队1,队2} ==")
# 推演：故障 C3 全窗口封闭；队1 的 C9 覆盖全窗口、队2 的 C9 覆盖 630-690。
# 只停一队时，另一队的重叠 C9 仍封着，J3 仍断（最早 630 或 600）；
# 两队都停后 C9 放开，C 可经 C9 绕行；队3 的 C2 在时段外，永不入选。
r = client.post(
    "/stop-plans",
    json={
        "note": "换展前演练：C3 过道临时走不通",
        "fault_corridor_id": "C3",
        "start_minute": 600,
        "end_minute": 720,
        "candidate_batch_ids": [b1, b2, b3],
    },
)
check("可行预案返回 201", r.status_code == 201, r.text)
plan = r.json()
pid = plan.get("plan_id")
check("返回预案编号 plan_id", isinstance(pid, int) and pid > 0, str(plan))
check("最少停工批次数 = 2", plan.get("stop_count") == 2, str(plan.get("stop_count")))
check(
    "停工清单恰为重叠封 C9 的两批 [b1,b2]（停一队不够）",
    sorted(plan.get("stop_batch_ids", [])) == sorted([b1, b2]),
    f"实际: {plan.get('stop_batch_ids')}",
)
check("候选名单按请求原样回显", plan.get("candidate_batch_ids") == [b1, b2, b3])
check("创建即复核为可用 usable=true", plan.get("usable") is True, str(plan.get("usable")))
check("演练窗口文本 10:00-12:00", plan.get("window_period") == "10:00-12:00",
      plan.get("window_period"))
check("故障过道回显 C3 且带端点", plan.get("fault_corridor_id") == "C3"
      and plan.get("fault_corridor_endpoints") == ["J2", "J3"], str(plan.get("fault_corridor_endpoints")))
check("响应标明仅演练模拟", plan.get("drill_only") is True)
check(
    "停工批次明细带回原封道",
    any(x["batch_id"] == b1 and x["exists"] is True and x["closures"] for x in plan.get("stopped_batches", [])),
    str(plan.get("stopped_batches")),
)

print("== 3. 凭编号取回原停工清单 ==")
r = client.get(f"/stop-plans/{pid}")
check("GET /stop-plans/{id} 返回 200", r.status_code == 200, r.text)
got = r.json()
check("取回的预案编号一致", got.get("plan_id") == pid)
check("原停工清单保持 [b1,b2] 不变",
      sorted(got.get("stop_batch_ids", [])) == sorted([b1, b2]),
      str(got.get("stop_batch_ids")))
check("当前获批安排下仍可用 usable=true", got.get("usable") is True,
      f"block={got.get('earliest_blocked_minute')} zones={got.get('affected_zones')}")
check("可用时无断路分钟", got.get("earliest_blocked_minute") is None
      and got.get("affected_zones") == [])
r = client.get("/stop-plans")
check("GET /stop-plans 列表 200 且含该预案",
      r.status_code == 200 and any(p.get("plan_id") == pid for p in r.json()["plans"]),
      r.text)
r = client.get("/stop-plans/999999")
check("未知预案编号返回 404", r.status_code == 404, r.text)

print("== 4. 新审批致预案失效：又一批 C9 重叠封道 10:50-11:40 ==")
b4 = submit_batch(
    "新审批队4：再次重叠封C9 10:50-11:40（不在原停工清单）",
    [{"corridor_id": "C9", "start_minute": 650, "end_minute": 700}],
)
check("新 C9 重叠批次获批 201（同过道叠加并集不变，审批侧仍安全）",
      b4 > b3, f"b4={b4}")
r = client.get(f"/stop-plans/{pid}")
check("失效复核请求仍返回 200（结论在 body）", r.status_code == 200, r.text)
rev = r.json()
check("原预案在新安排下 usable=false", rev.get("usable") is False, r.text)
check("首个断路分钟 = 650（10:50，新批封道生效起点）",
      rev.get("earliest_blocked_minute") == 650,
      f"实际: {rev.get('earliest_blocked_minute')}")
check("首个断路时间文本 = 10:50", rev.get("earliest_blocked_time") == "10:50",
      rev.get("earliest_blocked_time"))
check("当时受影响展区只有 C",
      [z["id"] for z in rev.get("affected_zones", [])] == ["C"],
      str(rev.get("affected_zones")))
check("原停工清单不被新审批改写（仍为 [b1,b2]）",
      sorted(rev.get("stop_batch_ids", [])) == sorted([b1, b2]),
      str(rev.get("stop_batch_ids")))
check("复核上下文列出当前全部获批批次",
      set(rev.get("usability", {}).get("current_approved_batch_ids", [])) == {b1, b2, b3, b4},
      str(rev.get("usability")))

print("== 5. 按新安排重立预案：最少停工扩为 {b1,b2,b4} 三批 ==")
r = client.post(
    "/stop-plans",
    json={
        "fault_corridor_id": "C3",
        "start_minute": 600,
        "end_minute": 720,
        "candidate_batch_ids": [b1, b2, b3, b4],
    },
)
check("新预案返回 201", r.status_code == 201, r.text)
plan2 = r.json()
pid2 = plan2.get("plan_id")
check("新预案编号更大", isinstance(pid2, int) and pid2 > pid, f"{pid} -> {pid2}")
check("最少停工 = [b1,b2,b4]（时段外的 b3 不选；缺任一队都有重叠覆盖）",
      sorted(plan2.get("stop_batch_ids", [])) == sorted([b1, b2, b4]),
      str(plan2.get("stop_batch_ids")))
check("停工数 = 3", plan2.get("stop_count") == 3)
check("新预案在当前安排下 usable=true", plan2.get("usable") is True)

print("== 6. 全停也无解：模拟故障打在展区A唯一通道 C5 → 409 且不落库 ==")
plans_before = len(client.get("/stop-plans").json()["plans"])
r = client.post(
    "/stop-plans",
    json={
        "note": "无解演练：C5 故障（A 唯一通道）",
        "fault_corridor_id": "C5",
        "start_minute": 600,
        "end_minute": 700,
        "candidate_batch_ids": [b3],
    },
)
check("无解返回 409", r.status_code == 409, r.text)
detail = r.json().get("detail", {})
check("错误码 stop_plan_infeasible", detail.get("error") == "stop_plan_infeasible", str(detail))
check("报最早走不通分钟 600", detail.get("earliest_blocked_minute") == 600, str(detail))
check("报最早走不通时间 10:00", detail.get("earliest_blocked_time") == "10:00")
check("受影响展区为 A",
      [z["id"] for z in detail.get("affected_zones", [])] == ["A"],
      str(detail.get("affected_zones")))
check("409 回报全停集合=候选 [b3]", detail.get("stop_batch_ids") == [b3],
      str(detail.get("stop_batch_ids")))
plans_after = len(client.get("/stop-plans").json()["plans"])
check("无解预案不入库（预案总数不变）", plans_after == plans_before,
      f"{plans_before} -> {plans_after}")
r = client.get(f"/stop-plans/{pid2}")
check("已存预案不受退案影响，仍可取回且可用",
      r.status_code == 200 and r.json().get("usable") is True, r.text)

print("== 7. 参数与引用校验 ==")
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C99", "start_minute": 600, "end_minute": 720,
    "candidate_batch_ids": [b1]})
check("未知故障过道返回 422", r.status_code == 422, r.text)
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C3", "start_minute": 720, "end_minute": 600,
    "candidate_batch_ids": [b1]})
check("演练区间起止倒置返回 422", r.status_code == 422)
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C3", "start_minute": 0, "end_minute": 1441,
    "candidate_batch_ids": [b1]})
check("结束分钟超 1440 返回 422", r.status_code == 422)
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C3", "start_minute": 600, "end_minute": 720,
    "candidate_batch_ids": list(range(1, 12))})
check("候选批次超过 10 个返回 422", r.status_code == 422)
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C3", "start_minute": 600, "end_minute": 720,
    "candidate_batch_ids": [99999]})
check("候选批次不存在返回 404", r.status_code == 404, r.text)
r = client.post("/stop-plans", json={
    "fault_corridor_id": "C3", "start_minute": 600, "end_minute": 720,
    "candidate_batch_ids": ["not-an-int"]})
check("候选编号类型错误返回 422", r.status_code == 422)

print("== 8. 兼容别名路由/字段 + 空停工集（无需停工也可立档） ==")
# 当前库在 12:40-13:20 没有任何生效封道（C9 批次均 12:00 前结束，
# C2 批次 13:20 才开始）；模拟故障 C9 单独封闭不影响任何开放展区绕行。
r = client.post("/plans", json={
    "note": "别名+别名字段演练：无需停工",
    "fault": "C9",
    "window_start": 760,
    "window_end": 800,
    "batch_ids": [],
})
check("POST /plans 别名 + fault/window_start/batch_ids 别名接受",
      r.status_code == 201, r.text)
alias_plan = r.json()
check("空候选求解出空停工清单 stop_count=0",
      alias_plan.get("stop_batch_ids") == [] and alias_plan.get("stop_count") == 0,
      str(alias_plan.get("stop_batch_ids")))
check("空停工集预案 usable=true", alias_plan.get("usable") is True)
alias_pid = alias_plan.get("plan_id")
r = client.get(f"/plans/{alias_pid}")
check("GET /plans/{id} 别名取回 200 且编号一致",
      r.status_code == 200 and r.json().get("plan_id") == alias_pid, r.text)
r = client.get(f"/stop-plan/{pid}")
check("GET /stop-plan/{id} 单数别名取回原预案",
      r.status_code == 200 and r.json().get("stop_batch_ids") == [b1, b2], r.text)

print("== 9. 回归：原有路线查询仍只计获批封道 ==")
r = client.get("/route", params={"zone_id": "C", "minute": 650})
body = r.json()
check("10:50 展区C 开放且物理可达（审批叠加始终安全）",
      r.status_code == 200 and body["zone_open"] is True and body["reachable"] is True,
      str(body)[:300])
check("10:50 生效封道含 C9（多批重叠并集）与 C2? 否",
      "C9" in body["closed_corridors"], str(body["closed_corridors"]))

print(f"\n结果：{passed} 通过，{failed} 失败")
sys.exit(1 if failed else 0)
