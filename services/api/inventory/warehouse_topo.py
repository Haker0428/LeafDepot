"""
厂区货架拓扑与盘点路径求解器
(2026-11-28) 按厂区实测地图建模, 替代原 |Δ垛号|×1000 加权贪心排序。

布局(与现场确认的地图一致):
  三个横段: 底段垛1-9(列数 1→13, 2-9→15), 中段垛10-18(10→4, 11-18→6),
            顶段垛19-27(19→24, 20-27→28); 底段与中段之间无横路
  每段 5 个垛位单元: 最左单垛(靠左墙, 仅 V1 可达) + 4 组背靠背双垛
  纵向走廊 V1~V5 全高贯通(V1-V4 在单元之间, V5 在最右侧)
  横向走廊仅两条: H2 在中段(10-18)排头上方, H1 在顶段上方
  入口: 左侧、底段排头高度, 只能进 V1

行车规则:
  只在 V1~V5 和 H1/H2 上行驶; 垛从紧邻走廊侧进出
  (背靠背垛左块走左走廊、右块走右走廊, 单垛 1/10/19 只走 V1);
  bin 三段: 第一段=垛号(定位段/单元/走廊), 第二段=垛内列号(纵向位置),
  第三段=深度(不影响行车, 同垛同列不同深度代价为0)

求解:
  储位按走廊分组 → 每条走廊两种扫向(自下往上/自上往下)做 2 状态 DP
  → 走廊顺序取 {V1→V5, V5→V1, 真距离贪心} 三候选最优
  全库形态即蛇形: 纵扫走廊、H1/H2 横移换走廊(实测比旧贪心省 ~46%)
"""
import logging
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------- 拓扑常量(现场变动时改这里) ----------------
BLOCK_COLS: Dict[int, int] = {
    1: 13, **{a: 15 for a in range(2, 10)},        # 底段 1-9
    10: 4, **{a: 6 for a in range(11, 19)},        # 中段 10-18
    19: 24, **{a: 28 for a in range(20, 28)},      # 顶段 19-27
}
UNIT_W, V_W, H_W = 6.0, 1.2, 1.8                   # 垛单元宽/纵走廊宽/横走廊宽(相对单位)
_PITCH = UNIT_W + V_W

# 各段纵向基线(底段贴0, 中段紧贴底段之上, H2 在中段之上, 顶段在 H2 之上)
_BAND_MAX = [max(BLOCK_COLS[a] for a in range(1, 10)),
             max(BLOCK_COLS[a] for a in range(10, 19)),
             max(BLOCK_COLS[a] for a in range(19, 28))]
BAND_BASE = [0.0,
             float(_BAND_MAX[0]),
             _BAND_MAX[0] + _BAND_MAX[1] + H_W]
V_X = [_PITCH * i + UNIT_W + V_W / 2 for i in range(4)] + [5 * UNIT_W + 5 * V_W - V_W / 2]
H_Y = [BAND_BASE[1] + _BAND_MAX[1] + H_W / 2,      # H2 中线
       BAND_BASE[2] + _BAND_MAX[2] + H_W / 2]      # H1 中线
START = (V_X[0], BAND_BASE[0] + _BAND_MAX[0])      # 入口: 左侧底段排头, 仅进 V1


def parse_bin(bin_code: str) -> Optional[Tuple[int, int, int]]:
    try:
        parts = str(bin_code).strip().split("-")
        if len(parts) != 3:
            return None
        return int(parts[0]), int(parts[1]), int(parts[2])
    except (ValueError, TypeError):
        return None


def _band_of(a: int) -> int:
    return 0 if a <= 9 else (1 if a <= 18 else 2)


def serving_point(a: int, b: int) -> Tuple[float, float, int]:
    """垛号+列号 → (服务点x=所在走廊, y=段基线+列号, 走廊序号0-4)"""
    band = _band_of(a)
    local = a - 9 * band
    if local == 1:            # 单垛(1/10/19)靠左墙: 只走 V1
        ci = 0
    elif local % 2 == 0:      # 背靠背左块: 左侧走廊
        ci = local // 2 - 1
    else:                     # 背靠背右块: 右侧走廊
        ci = local // 2
    return V_X[ci], BAND_BASE[band] + b, ci


def _travel(p: Tuple[float, float], q: Tuple[float, float]) -> float:
    """走廊网代价: 同走廊直行; 换走廊必须经 H1/H2 横移。"""
    if abs(p[0] - q[0]) < 1e-9:
        return abs(p[1] - q[1])
    return min(abs(p[1] - h) + abs(p[0] - q[0]) + abs(h - q[1]) for h in H_Y)


def _seq_cost(seq: List[Tuple[float, float]]) -> float:
    total, cur = 0.0, START
    for pt in seq:
        total += _travel(cur, pt)
        cur = pt
    return total


def sort_bins(bin_locations: List[str]) -> Tuple[List[str], str]:
    """走廊 DP 寻路。返回 (排序后的 bin 列表, 计划描述)。

    无法解析的 bin 追加在末尾(保持原顺序); 未落进任何已知垛号的 bin
    (垛号>27 等)同样追加末尾, 由调用方日志提示。
    """
    # 走廊 → {垛号 → {y → bins}}: 走廊内两垛分开, 服务完一垛再换另一垛
    # (2026-12-03 客户反馈: 两垛按y混排导致左右交替服务, 车频繁掉头,
    #  路径虽短时间反而长; 改为同垛连续服务+换垛反向扫, 每走廊只掉一次头)
    cor_cells: Dict[int, Dict[int, Dict[float, List[str]]]] = {}
    tail: List[str] = []
    for b in bin_locations:
        parsed = parse_bin(b)
        if parsed is None:
            logger.warning(f"[寻路] 无法解析 bin 代码: {b}, 排到末尾")
            tail.append(b)
            continue
        a, c, _depth = parsed
        if a not in BLOCK_COLS:
            logger.warning(f"[寻路] 未知垛号 {a}: {b}, 排到末尾")
            tail.append(b)
            continue
        x, y, ci = serving_point(a, c)
        cor_cells.setdefault(ci, {}).setdefault(a, {}).setdefault(y, []).append(b)

    if not cor_cells:
        return list(bin_locations), "无可解析储位, 原序返回"

    def sweep_cost(cur, ci, ys, end):
        lo, hi = min(ys), max(ys)
        entry = hi if end == "lo" else lo
        return _travel(cur, (V_X[ci], entry)) + (hi - lo), (V_X[ci], lo if end == "lo" else hi)

    def cor_ys(ci):
        return [y for blk in cor_cells[ci].values() for y in blk]

    def cost_for_order(cors):
        states = {}
        for ci in cors:
            ys = cor_ys(ci)
            nxt = {}
            for end in ("lo", "hi"):
                cands = []
                if not states:
                    cst, pos = sweep_cost(START, ci, ys, end)
                    cands.append((cst, [(ci, pos)]))
                else:
                    for _e, (pc, ppath) in states.items():
                        cst, pos = sweep_cost(ppath[-1][1], ci, ys, end)
                        cands.append((pc + cst, ppath + [(ci, pos)]))
                nxt[end] = min(cands, key=lambda t: t[0])
            states = nxt
        return min(states.values(), key=lambda t: t[0])

    # (2026-12-04 客户实测反馈) 走廊内改固定模式: 从H2进/H2出, 段序 底→中→顶,
    # 段内垛蛇形且终点锚定近H2端(底段收大号/中段收大号/顶段收小号)——
    # 消除"进走廊空跑到远端+出走廊空跑回横路"两趟浪费(实测20多秒);
    # 成对垛即为客户规则: 顶段奇数垛小→大/偶数大→小, 底段奇数大→小/偶数小→大;
    # 孤垛自动反向收在出口端。不同排/层之间不做连续性关联(换向必下叉)。
    def cor_span(ci):
        ys = cor_ys(ci)
        return max(ys) - min(ys)

    H2Y = H_Y[0]
    def order_cost(order):
        cur_x, total = START[0], 0.0
        for ci in order:
            total += abs(cur_x - V_X[ci]) + cor_span(ci) + 10.0  # 10=段间跳转开销
            cur_x = V_X[ci]
        return total

    cors = sorted(cor_cells)
    greedy_order, cur_x, left = [], START[0], set(cors)
    while left:
        ci = min(left, key=lambda k: abs(cur_x - V_X[k]) + cor_span(k))
        greedy_order.append(ci)
        left.discard(ci)
        cur_x = V_X[ci]
    order = min((cors, cors[::-1], greedy_order), key=order_cost)

    def band_of(a):
        return 0 if a <= 9 else (1 if a <= 18 else 2)

    # 段的收尾目标端: 底/中段收"大号"(y高, 近H2), 顶段收"小号"(y低, 近H2)
    BAND_END_BIG = {0: True, 1: True, 2: False}

    ordered: List[str] = []
    plan = []
    for ci in order:
        segs = []
        for band in (0, 1, 2):
            racks = sorted(a for a in cor_cells[ci] if band_of(a) == band)
            if not racks:
                continue
            n = len(racks)
            end_big = BAND_END_BIG[band]
            # 蛇形后最终停在: n奇=seed远端, n偶=seed近端 → 反推首垛方向
            seed_big = end_big if n % 2 == 0 else (not end_big)
            last_layer = None  # 本垛内上一列的收扫层(跨垛必下叉, 不衔接)
            for i, a in enumerate(racks):
                down = seed_big if i % 2 == 0 else (not seed_big)
                for y in sorted(cor_cells[ci][a], reverse=down):
                    # (2026-12-05 客户反馈) 列内层序蛇形衔接: 起扫层贴近上一列
                    # 收扫层——首列从最低层升, 后续列按贴近端选择升/降,
                    # 跨列平移时层高对齐, 每垛只一次完整升叉/降叉
                    bins_l = sorted(cor_cells[ci][a][y], key=lambda b: int(b.split("-")[2]))
                    if last_layer is None:
                        seq = bins_l
                    else:
                        lo = int(bins_l[0].split("-")[2])
                        hi = int(bins_l[-1].split("-")[2])
                        seq = bins_l[::-1] if abs(last_layer - hi) <= abs(last_layer - lo) else bins_l
                    ordered.extend(seq)
                    last_layer = int(seq[-1].split("-")[2])
                segs.append(f"垛{a}{'↓' if down else '↑'}")
        plan.append(f"V{ci + 1}[{'+'.join(segs)}]")
    ordered.extend(tail)
    return ordered, f"{plan} H2进出({len(bin_locations)}位)"
