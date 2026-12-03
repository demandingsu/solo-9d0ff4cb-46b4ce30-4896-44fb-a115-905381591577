"""封道审批 + 停工预案演练 API。

- 内置展馆入口、双向过道、各展区当天开放时段（见 app/data.py）。
- 场务批量申报封道：与已获批封道叠加后逐分钟校验，任一开放展区从入口
  走不通则整批退回，并指出最早走不通的分钟和当时受影响的展区。
- 校验与入库在同一事务内串行完成，同时送审的批次获批后叠加也必然安全。
- 路线查询只计入已批准的封道。
- 停工预案（/stop-plans）：给定模拟故障过道、演练分钟区间和最多 10 个
  可暂停获批批次，求让各开放展区全程可达的最少停工批次；可行预案入
  SQLite 并返回编号，凭编号可取回原停工清单并复核当前获批安排下是否
  仍可用。故障与停工仅为演练模拟，不改动封道审批数据。
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db, logic, plan as plan_logic
from .data import CORRIDORS, ENTRANCE, NODES, ZONES, hhmm
from .schemas import BatchIn, StopPlanIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logic.check_base_graph()
    db.connect()
    yield


app = FastAPI(
    title="展馆封道审批与停工预案 API",
    description=(
        "换展封过道审批 + 换展前停工预案演练：批量申报、逐分钟可达性校验、"
        "断路整批退回、按分钟查路线；停工预案按模拟故障过道与演练区间求"
        "最少停工批次，存档后可凭编号复核新审批是否已使预案失效。"
        "时间均为当日分钟，含起点、不含终点。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/layout", summary="内置展馆布局：入口、过道、展区开放时段")
def get_layout() -> dict:
    return {
        "entrance": ENTRANCE,
        "nodes": [{"id": nid, "name": name} for nid, name in NODES.items()],
        "corridors": [
            {"id": cid, "endpoints": [a, b], "bidirectional": True}
            for cid, (a, b) in CORRIDORS.items()
        ],
        "zones": [
            {
                "id": zid,
                "name": NODES[zid],
                "open_start": info["open_start"],
                "open_end": info["open_end"],
                "open_hours": f"{hhmm(info['open_start'])}-{hhmm(info['open_end'])}",
            }
            for zid, info in ZONES.items()
        ],
    }


@app.post("/batches", status_code=201, summary="批量申报封道（整批同过同退）")
def submit_batch(batch: BatchIn) -> dict:
    unknown = sorted({c.corridor_id for c in batch.closures} - set(CORRIDORS))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"未知过道编号: {unknown}，可选: {sorted(CORRIDORS)}",
        )

    new_closures = [(c.corridor_id, c.start_minute, c.end_minute) for c in batch.closures]

    # 校验 + 入库在同一事务内串行完成：同时送审的批次逐一校验，
    # 后到的批次校验时已包含先获批批次的封道，叠加后依然安全。
    with db.write_txn() as conn:
        approved = db.load_approved_closures(conn)
        blocked = logic.find_earliest_blocked(approved + new_closures)
        if blocked is not None:
            minute = blocked["minute"]
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "batch_rejected",
                    "message": "与已获批封道叠加后，有展区在开放时段从入口走不通，整批退回",
                    "earliest_blocked_minute": minute,
                    "earliest_blocked_time": hhmm(minute),
                    "affected_zones": [
                        {"id": z, "name": NODES[z]} for z in blocked["zones"]
                    ],
                },
            )
        batch_id = db.insert_batch(conn, batch.note, new_closures)

    return {
        "batch_id": batch_id,
        "status": "approved",
        "closures": [
            {
                "corridor_id": cid,
                "start_minute": start,
                "end_minute": end,
                "period": f"{hhmm(start)}-{hhmm(end)}",
            }
            for cid, start, end in new_closures
        ],
    }


@app.get("/batches", summary="已获批的封道批次列表")
def get_batches() -> dict:
    batches = db.list_batches()
    for batch in batches:
        for closure in batch["closures"]:
            closure["period"] = (
                f"{hhmm(closure['start_minute'])}-{hhmm(closure['end_minute'])}"
            )
    return {"batches": batches}


# ---------------------------------------------------------------------------
# 停工预案演练
# ---------------------------------------------------------------------------


def _zone_refs(zone_ids: list[str]) -> list[dict]:
    return [{"id": zid, "name": NODES[zid]} for zid in zone_ids]


def _build_plan_report(plan: dict) -> dict:
    """把库存预案原文与"当前获批安排下是否仍可用"的复核结果组装成响应。

    复核严格按原停工清单（存库的 stop_batch_ids）重放演练：
    故障过道与演练区间不变；当前全部已获批封道中，属于原停工批次的部分
    在演练区间内暂停，其余（含新审批批次、重叠覆盖同过道的其他批次）照封。
    """
    fault = plan["fault_corridor_id"]
    w0, w1 = plan["window_start"], plan["window_end"]
    stop_ids = list(plan["stop_batch_ids"])

    current_closures = db.snapshot_closures_with_batch()
    blocked = plan_logic.first_blocked_for_config(
        fault, w0, w1, current_closures, stop_ids
    )

    batches = {batch["id"]: batch for batch in db.list_batches()}
    stopped_batches: list[dict] = []
    for bid in stop_ids:
        batch = batches.get(bid)
        if batch is None:
            # 当前版本没有批次删除接口，正常不会发生；仍稳妥地原样回报清单。
            stopped_batches.append(
                {
                    "batch_id": bid,
                    "exists": False,
                    "note": None,
                    "created_at": None,
                    "closures": [],
                }
            )
            continue
        stopped_batches.append(
            {
                "batch_id": bid,
                "exists": True,
                "note": batch["note"],
                "created_at": batch["created_at"],
                "closures": [
                    {
                        "corridor_id": c["corridor_id"],
                        "start_minute": c["start_minute"],
                        "end_minute": c["end_minute"],
                        "period": f"{hhmm(c['start_minute'])}-{hhmm(c['end_minute'])}",
                    }
                    for c in batch["closures"]
                ],
            }
        )

    endpoint_a, endpoint_b = CORRIDORS[fault]
    return {
        "plan_id": plan["id"],
        "id": plan["id"],
        "note": plan["note"],
        "created_at": plan["created_at"],
        "fault_corridor_id": fault,
        "fault_corridor_endpoints": [endpoint_a, endpoint_b],
        "fault_corridor_desc": f"{NODES[endpoint_a]} ↔ {NODES[endpoint_b]}",
        "start_minute": w0,
        "end_minute": w1,
        "window_period": f"{hhmm(w0)}-{hhmm(w1)}",
        "candidate_batch_ids": list(plan["candidate_batch_ids"]),
        "stop_batch_ids": stop_ids,
        "stop_count": len(stop_ids),
        "stopped_batches": stopped_batches,
        # 核心结论：原停工清单在当前获批安排下是否仍保证全程可达
        "usable": blocked is None,
        "usability": {
            "usable": blocked is None,
            "check_basis": "current_approved_batches",
            "fault_corridor_id": fault,
            "window_start_minute": w0,
            "window_end_minute": w1,
            "window_period": f"{hhmm(w0)}-{hhmm(w1)}",
            "stopped_batch_ids": stop_ids,
            "current_approved_batch_ids": sorted(batches),
        },
        "earliest_blocked_minute": blocked.minute if blocked else None,
        "earliest_blocked_time": hhmm(blocked.minute) if blocked else None,
        "affected_zones": _zone_refs(blocked.zones if blocked else []),
        "drill_only": True,
        "simulation_note": (
            "故障过道与停工均为演练模拟，不修改封道审批数据；停工仅在演练"
            "区间内暂停所选批次的全部封道，仍被其他批次（含新审批、重叠"
            "覆盖同过道者）覆盖的过道照封。"
        ),
    }


@app.post(
    "/stop-plans",
    status_code=201,
    summary="停工预案演练：填故障过道+演练区间+≤10个候选批次，求最少停工批次并存档",
)
@app.post(
    "/stop-plan",
    status_code=201,
    include_in_schema=False,
    operation_id="create_stop_plan_singular_alias",
)
@app.post(
    "/plans",
    status_code=201,
    include_in_schema=False,
    operation_id="create_stop_plan_alias",
)
def create_stop_plan(payload: StopPlanIn) -> dict:
    fault = payload.fault_corridor_id
    w0, w1 = payload.start_minute, payload.end_minute
    candidates = list(payload.candidate_batch_ids)

    if fault not in CORRIDORS:
        raise HTTPException(
            status_code=422,
            detail=f"未知故障过道编号: {fault}，可选: {sorted(CORRIDORS)}",
        )

    # 求解与入库在同一写事务、同一把写锁内：与批次审批串行，
    # 求解依据的获批封道快照与随后落库的预案彼此一致。
    with db.write_txn() as conn:
        closures = db.load_closures_with_batch(conn)
        present = db.existing_batch_ids(conn, candidates)
        missing = [bid for bid in candidates if bid not in present]
        if missing:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"可暂停批次不存在或尚未获批: {missing}；"
                    f"当前已获批批次: {sorted(present)}"
                ),
            )

        stop_ids, blocked = plan_logic.solve_minimal_stop_set(
            fault, w0, w1, closures, candidates
        )
        if blocked is not None:
            # 全停也无解：只回报，不写 stop_plans / stop_plan_items。
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stop_plan_infeasible",
                    "message": (
                        "模拟故障叠加当前获批封道后，即使暂停全部候选批次，"
                        "演练时段内仍有开放展区从入口走不通；本次不立预案"
                    ),
                    "fault_corridor_id": fault,
                    "start_minute": w0,
                    "end_minute": w1,
                    "window_period": f"{hhmm(w0)}-{hhmm(w1)}",
                    "candidate_batch_ids": candidates,
                    "stop_batch_ids": sorted(candidates),
                    "earliest_blocked_minute": blocked.minute,
                    "earliest_blocked_time": hhmm(blocked.minute),
                    "affected_zones": _zone_refs(blocked.zones),
                },
            )

        plan_id = db.insert_stop_plan(
            conn,
            note=payload.note,
            fault_corridor_id=fault,
            window_start=w0,
            window_end=w1,
            candidate_batch_ids=candidates,
            stop_batch_ids=stop_ids or [],
        )

    plan = db.get_stop_plan(plan_id)
    report = _build_plan_report(plan)
    report["status"] = "created"
    return report


@app.get("/stop-plans", summary="已存档的停工预案列表")
@app.get(
    "/plans",
    include_in_schema=False,
    operation_id="list_stop_plans_alias",
)
def get_stop_plans() -> dict:
    plans = db.list_stop_plans()
    return {
        "plans": [
            {
                "plan_id": plan["id"],
                "note": plan["note"],
                "created_at": plan["created_at"],
                "fault_corridor_id": plan["fault_corridor_id"],
                "start_minute": plan["window_start"],
                "end_minute": plan["window_end"],
                "window_period": (
                    f"{hhmm(plan['window_start'])}-{hhmm(plan['window_end'])}"
                ),
                "candidate_batch_ids": list(plan["candidate_batch_ids"]),
                "stop_batch_ids": list(plan["stop_batch_ids"]),
                "stop_count": len(plan["stop_batch_ids"]),
            }
            for plan in plans
        ]
    }


@app.get(
    "/stop-plans/{plan_id}",
    summary="凭编号取回原停工清单，并复核其在当前获批安排下是否仍可用",
)
@app.get(
    "/stop-plan/{plan_id}",
    include_in_schema=False,
    operation_id="get_stop_plan_singular_alias",
)
@app.get(
    "/plans/{plan_id}",
    include_in_schema=False,
    operation_id="get_stop_plan_alias",
)
def get_stop_plan(plan_id: int) -> dict:
    plan = db.get_stop_plan(plan_id)
    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"未知停工预案编号: {plan_id}",
        )
    return _build_plan_report(plan)


@app.get("/route", summary="按分钟查从入口到指定开放展区的路线（只计已批准封道）")
def get_route(
    zone_id: str = Query(description="展区编号，如 C", examples=["C"]),
    minute: int = Query(ge=0, le=1439, description="当日分钟，0-1439", examples=[630]),
) -> dict:
    if zone_id not in ZONES:
        raise HTTPException(
            status_code=404,
            detail=f"未知展区: {zone_id}，可选: {sorted(ZONES)}",
        )
    info = ZONES[zone_id]
    zone_open = info["open_start"] <= minute < info["open_end"]

    approved = db.load_approved_closures(db.connect())
    steps = logic.shortest_path(zone_id, minute, approved)

    return {
        "zone_id": zone_id,
        "zone_name": NODES[zone_id],
        "minute": minute,
        "time": hhmm(minute),
        "zone_open": zone_open,
        "zone_open_hours": f"{hhmm(info['open_start'])}-{hhmm(info['open_end'])}",
        "reachable": steps is not None,
        "closed_corridors": sorted(logic.closed_at(approved, minute)),
        "path": steps,
        "path_text": (
            " -> ".join([ENTRANCE] + [s["to"] for s in steps]) if steps is not None else None
        ),
    }
