"""图逻辑：可达性校验与路线查询。

封道、开放时段都是"含起点、不含终点"的当日分钟区间：
某分钟 m 上，区间 [start, end) 生效当且仅当 start <= m < end。
"""

from collections import deque

from .data import CORRIDORS, DAY_MINUTES, ENTRANCE, NODES, ZONES

# 一条封道记录：(corridor_id, start_minute, end_minute)
Closure = tuple[str, int, int]


def build_adjacency(closed: set[str]) -> dict[str, list[tuple[str, str]]]:
    """按被封过道集合建邻接表。邻居按过道编号排序，保证结果确定。"""
    adj: dict[str, list[tuple[str, str]]] = {node: [] for node in NODES}
    for cid in sorted(CORRIDORS):
        if cid in closed:
            continue
        a, b = CORRIDORS[cid]
        adj[a].append((b, cid))
        adj[b].append((a, cid))
    return adj


def closed_at(closures: list[Closure], minute: int) -> set[str]:
    """某分钟生效的封道过道集合（含起点、不含终点）。"""
    return {cid for cid, start, end in closures if start <= minute < end}


def open_zones_at(minute: int) -> list[str]:
    """某分钟处于开放时段的展区。"""
    return sorted(
        z for z, info in ZONES.items()
        if info["open_start"] <= minute < info["open_end"]
    )


def reachable_nodes(closed: set[str]) -> set[str]:
    """从入口出发、绕开被封过道后能到达的节点集合（BFS）。"""
    adj = build_adjacency(closed)
    seen = {ENTRANCE}
    queue: deque[str] = deque([ENTRANCE])
    while queue:
        node = queue.popleft()
        for nxt, _cid in adj[node]:
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def find_earliest_blocked(closures: list[Closure]) -> dict | None:
    """在全天逐分钟检查：任一开放展区从入口走不通的最早分钟。

    返回 None 表示全天所有开放展区都走得通；
    否则返回 {"minute": 最早走不通的分钟, "zones": [当时受影响的展区]}。
    """
    lo = min(info["open_start"] for info in ZONES.values())
    hi = max(info["open_end"] for info in ZONES.values())
    for minute in range(lo, hi):
        zones = open_zones_at(minute)
        if not zones:
            continue
        closed = closed_at(closures, minute)
        if not closed:
            continue  # 无封道时基础图连通（启动时已断言），必然全通
        reachable = reachable_nodes(closed)
        blocked = [z for z in zones if z not in reachable]
        if blocked:
            return {"minute": minute, "zones": blocked}
    return None


def shortest_path(zone: str, minute: int, approved: list[Closure]) -> list[dict] | None:
    """某分钟从入口到指定展区的最短路线（按经过过道数，BFS）。

    只计入 approved 里给出的已批准封道。
    返回 None 表示走不通；否则返回途经步骤列表。
    """
    closed = closed_at(approved, minute)
    adj = build_adjacency(closed)
    prev: dict[str, tuple[str, str] | None] = {ENTRANCE: None}
    queue: deque[str] = deque([ENTRANCE])
    while queue:
        node = queue.popleft()
        if node == zone:
            break
        for nxt, cid in adj[node]:
            if nxt not in prev:
                prev[nxt] = (node, cid)
                queue.append(nxt)
    if zone not in prev:
        return None
    steps: list[dict] = []
    node = zone
    while prev[node] is not None:
        parent, cid = prev[node]
        steps.append({"from": parent, "to": node, "corridor": cid})
        node = parent
    steps.reverse()
    return steps


def check_base_graph() -> None:
    """启动自检：无任何封道时，所有展区都必须从入口可达。"""
    reachable = reachable_nodes(set())
    missing = [z for z in ZONES if z not in reachable]
    assert not missing, f"内置布局不连通，展区不可达: {missing}"
    assert DAY_MINUTES == 1440
