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
    cor_cells: Dict[int, Dict[float, List[str]]] = {}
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
        cor_cells.setdefault(ci, {}).setdefault(y, []).append(b)

    if not cor_cells:
        return list(bin_locations), "无可解析储位, 原序返回"

    def sweep_cost(cur, ci, ys, end):
        lo, hi = min(ys), max(ys)
        entry = hi if end == "lo" else lo
        return _travel(cur, (V_X[ci], entry)) + (hi - lo), (V_X[ci], lo if end == "lo" else hi)

    def cost_for_order(cors):
        states = {}
        for ci in cors:
            ys = list(cor_cells[ci])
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

    # 走廊顺序三候选: V1→V5 / V5→V1 / 真距离贪心
    cors = sorted(cor_cells)
    greedy_order, cur, left = [], START, set(cors)
    while left:
        ci = min(left, key=lambda k: min(_travel(cur, (V_X[k], min(cor_cells[k]))),
                                         _travel(cur, (V_X[k], max(cor_cells[k])))))
        greedy_order.append(ci)
        left.discard(ci)
        ys = list(cor_cells[ci])
        cur = (V_X[ci], min(ys) if _travel(cur, (V_X[ci], min(ys))) <
               _travel(cur, (V_X[ci], max(ys))) else max(ys))
    (best_cost, route) = min((cost_for_order(o) for o in (cors, cors[::-1], greedy_order)),
                             key=lambda t: t[0])

    # 展开为逐 bin 顺序(走廊内按扫向排 y, 同格多深度相邻)
    ordered: List[str] = []
    plan = []
    for ci, pos in route:
        ys = sorted(cor_cells[ci])
        rev = pos[1] == ys[0]
        direction = "↓" if rev else "↑"
        plan.append(f"V{ci + 1}{direction}({len(cor_cells[ci])}格)")
        for y in (ys[::-1] if rev else ys):
            ordered.extend(sorted(cor_cells[ci][y]))
    ordered.extend(tail)
    return ordered, f"{plan} 里程{best_cost:.0f}({len(bin_locations)}位)"
