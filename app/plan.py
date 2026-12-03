"""停工预案求解与有效性复核（演练专用，不改动已获批封道）。

演练语义（与需求逐条对应）：

1. 场务填入一条**故障过道** ``fault`` 与一个**当日分钟区间**
   ``[w0, w1)``（含起点、不含终点）：故障过道在整个演练时段内模拟为不可通行。
2. 给出最多 ``MAX_CANDIDATES`` 个**可暂停的已获批批次**（候选集合 C）。
3. 选中停工的批次 S ⊆ C：只在演练时段 ``[w0, w1)`` 内暂停该批的**全部封道**；
   时段外一切照旧。未被选中的候选批次、以及不在候选名单里的已获批批次，
   其封道照常生效——同一条过道被多个批次重叠覆盖时，只要还有一个未停工
   批次（或故障本身）覆盖它，该过道仍然封着。
4. 逐分钟检查演练时段：每个当时处于开放时段的展区都必须能从入口到达，
   即"各开放展区全程走得到"。
5. 目标：在所有可行的 S 中取**批次数最少**的一个；同基数时取批次编号
   字典序最小的子集，保证结果确定、可复现。
6. 若连"暂停全部候选批次"都无解，返回最早走不通的分钟与受影响展区，
   由 API 层拒绝立预案（409，不落库）。

实现上利用内置布局只有 9 条过道（闭道集合最多 2^9=512 种）：
预先算好每种闭道掩码下哪些展区不可达，子集枚举时每分钟只需位运算，
10 个候选最多 2^10=1024 个子集，整次求解在毫秒级完成。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations

from .data import CORRIDORS, ZONES
from .logic import open_zones_at, reachable_nodes

MAX_CANDIDATES = 10

# 封道记录（带所属批次）：(batch_id, corridor_id, start_minute, end_minute)
BatchClosure = tuple[int, str, int, int]

# 过道按编号排序后的位序（C1..C9），闭道集合 -> 9 位掩码
CORRIDOR_IDS: list[str] = sorted(CORRIDORS)
CORRIDOR_BITS: dict[str, int] = {cid: 1 << i for i, cid in enumerate(CORRIDOR_IDS)}
_CORRIDOR_COUNT = len(CORRIDOR_IDS)

# 展区按编号排序后的位序（A..D），展区集合 -> 4 位掩码
ZONE_IDS: list[str] = sorted(ZONES)
ZONE_BITS: dict[str, int] = {zid: 1 << i for i, zid in enumerate(ZONE_IDS)}
_ZONE_COUNT = len(ZONE_IDS)


@dataclass(frozen=True)
class Blocked:
    """某次配置下最早的断路点。"""

    minute: int
    zones: list[str]


def _unreachable_zone_mask(closed_mask: int) -> int:
    """给定闭道掩码，返回从入口不可达的展区位掩码（BFS 只算一次）。"""
    closed = {
        CORRIDOR_IDS[i]
        for i in range(_CORRIDOR_COUNT)
        if closed_mask & (1 << i)
    }
    reachable = reachable_nodes(closed)
    bad = 0
    for i, zid in enumerate(ZONE_IDS):
        if zid not in reachable:
            bad |= 1 << i
    return bad


# 512 种闭道掩码 -> 不可达展区掩码，模块加载时一次性算好
UNREACHABLE_ZONE_MASK: list[int] = [
    _unreachable_zone_mask(mask) for mask in range(1 << _CORRIDOR_COUNT)
]

# 每个演练分钟的开放展区位掩码（分钟范围 0..1439）
OPEN_ZONE_MASK_BY_MINUTE: list[int] = [
    sum(ZONE_BITS[z] for z in open_zones_at(m)) for m in range(1440)
]


def zones_from_mask(mask: int) -> list[str]:
    """展区位掩码 -> 按编号排序的展区 id 列表。"""
    return [ZONE_IDS[i] for i in range(_ZONE_COUNT) if mask & (1 << i)]


def first_blocked_for_config(
    fault_corridor: str,
    window_start: int,
    window_end: int,
    closures: Sequence[BatchClosure],
    stopped_batch_ids: Sequence[int],
) -> Blocked | None:
    """直接按分钟模拟某一停工集合 S。

    用于预案创建后的复核与凭编号取回时的"当前安排是否仍可用"复核。
    演练时段内，``stopped_batch_ids`` 中批次的全部封道被暂停；故障过道
    全程封闭；其余封道按各自区间生效。返回最早断路点，全程可达则 None。
    """
    stopped = set(stopped_batch_ids)
    fault_bit = CORRIDOR_BITS[fault_corridor]
    for minute in range(window_start, window_end):
        open_mask = OPEN_ZONE_MASK_BY_MINUTE[minute]
        if open_mask == 0:
            continue
        closed_mask = fault_bit
        for batch_id, corridor_id, start, end in closures:
            if batch_id in stopped:
                continue  # 停工批次：演练时段内暂停其全部封道
            if start <= minute < end:
                bit = CORRIDOR_BITS.get(corridor_id)
                if bit is not None:
                    closed_mask |= bit
        bad = open_mask & UNREACHABLE_ZONE_MASK[closed_mask]
        if bad:
            return Blocked(minute=minute, zones=zones_from_mask(bad))
    return None


def solve_minimal_stop_set(
    fault_corridor: str,
    window_start: int,
    window_end: int,
    closures: Sequence[BatchClosure],
    candidate_batch_ids: Sequence[int],
) -> tuple[list[int] | None, Blocked | None]:
    """求最少停工批次集合。

    返回 ``(stop_ids, blocked)``：

    - 有解：``stop_ids`` 为最优停工批次 id（升序、同基数下字典序最小），
      ``blocked`` 为 None；
    - 全停也无解：``stop_ids`` 为 None，``blocked`` 是"暂停全部候选批次"
      配置下的最早断路点（API 据此返回 409，且不立预案）。
    """
    candidates = sorted(dict.fromkeys(candidate_batch_ids))  # 去重 + 升序
    k = len(candidates)
    index_of = {bid: i for i, bid in enumerate(candidates)}

    # 逐分钟画像：base = 故障 + 非候选批次的生效封道（永远在）；
    # cover[j] = 第 j 个候选批次在该分钟覆盖的过道掩码。
    profiles: list[tuple[int, int, tuple[int, ...]]] = []
    fault_bit = CORRIDOR_BITS[fault_corridor]
    for minute in range(window_start, window_end):
        open_mask = OPEN_ZONE_MASK_BY_MINUTE[minute]
        base = fault_bit
        cover = [0] * k
        for batch_id, corridor_id, start, end in closures:
            if not (start <= minute < end):
                continue
            bit = CORRIDOR_BITS.get(corridor_id)
            if bit is None:
                continue
            j = index_of.get(batch_id)
            if j is None:
                base |= bit  # 非候选批次：不可暂停，照封
            else:
                cover[j] |= bit
        profiles.append((open_mask, base, tuple(cover)))

    all_candidates_mask = (1 << k) - 1

    def scan(stop_mask: int) -> Blocked | None:
        """stop_mask 第 j 位置 1 表示候选 j 被停工（其覆盖从闭道集合剔除）。"""
        remaining = all_candidates_mask ^ stop_mask
        for minute, (open_mask, base, cover) in zip(
            range(window_start, window_end), profiles, strict=True
        ):
            closed_mask = base
            active = remaining
            while active:
                lsb = active & -active
                j = lsb.bit_length() - 1
                closed_mask |= cover[j]
                active ^= lsb
            bad = open_mask & UNREACHABLE_ZONE_MASK[closed_mask]
            if bad:
                return Blocked(minute=minute, zones=zones_from_mask(bad))
        return None

    # 先试"全部候选都停工"：这是可暂停范围的最大努力。
    full_block = scan(all_candidates_mask)
    if full_block is not None:
        return None, full_block

    # 按停工批次数从小到大枚举；同基数用 combinations 的字典序，
    # 候选已按批次号升序，故首个可行解即"最少且编号字典序最小"。
    for size in range(k + 1):
        for combo in combinations(range(k), size):
            stop_mask = 0
            for j in combo:
                stop_mask |= 1 << j
            if scan(stop_mask) is None:
                return [candidates[j] for j in combo], None

    # 理论不可达：full_stop 已确认可行。
    raise RuntimeError("停工预案求解器状态异常：全停可行但枚举未找到解")
