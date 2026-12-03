"""封道审批 API。

- 内置展馆入口、双向过道、各展区当天开放时段（见 app/data.py）。
- 场务批量申报封道：与已获批封道叠加后逐分钟校验，任一开放展区从入口
  走不通则整批退回，并指出最早走不通的分钟和当时受影响的展区。
- 校验与入库在同一事务内串行完成，同时送审的批次获批后叠加也必然安全。
- 路线查询只计入已批准的封道。
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db, logic
from .data import CORRIDORS, ENTRANCE, NODES, ZONES, hhmm
from .schemas import BatchIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logic.check_base_graph()
    db.connect()
    yield


app = FastAPI(
    title="展馆封道审批 API",
    description=(
        "换展封过道审批：批量申报、逐分钟可达性校验、断路整批退回、"
        "按分钟查入口到开放展区的路线（只计已批准封道）。"
        "时间均为当日分钟，含起点、不含终点。"
    ),
    version="1.0.0",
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
