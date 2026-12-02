#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
查找大量盘点了"徽商"品规的任务。

扫描 output/history_data/ 下全部任务 Excel, 按品规名称(系统)/实际品规(识别)
包含"徽商"统计每个任务的徽商储位数与数量, 排序输出并标记"大量盘点"。

用法(远程机, root):
    /root/miniconda3/envs/tobacco_env/bin/python tools/find_huizhan_tasks.py
可选: 传入目录参数覆盖默认扫描位置(本地测试用):
    python tools/find_huizhan_tasks.py /path/to/history_data
"""
import sys
from pathlib import Path
from datetime import datetime

import openpyxl

KEYWORD = "徽商"
BIG_COUNT = 10     # 徽商储位数 ≥ 此值视为"大量"
BIG_RATIO = 0.30   # 或 占任务储位总数比例 ≥ 此值

def log(msg): print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

def main():
    root = Path(__file__).resolve().parent.parent
    data_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "output" / "history_data"
    if not data_dir.exists():
        log(f"[FAIL] 目录不存在: {data_dir}")
        return 1
    files = sorted(f for f in data_dir.glob("*.xlsx") if not f.name.startswith("~$"))
    log(f"扫描目录: {data_dir}")
    log(f"任务文件数: {len(files)}")
    if not files:
        log("[WARN] 没有可扫描的 xlsx")
        return 0

    results = []
    for i, fp in enumerate(files, 1):
        task = fp.stem
        try:
            wb = openpyxl.load_workbook(fp, read_only=True)
            ws = wb.active
            rows = ws.iter_rows(values_only=True)
            header = list(next(rows, []))
            col = {h: j for j, h in enumerate(header) if h}
            need = ["品规名称", "实际品规", "库存数量", "实际数量"]
            missing = [c for c in need if c not in col]
            if missing:
                log(f"[WARN] {task}: 缺列{missing}, 表头={header[:8]}... 跳过")
                wb.close()
                continue
            cs, ca = col["品规名称"], col["实际品规"]
            cq, cqa = col.get("库存数量"), col.get("实际数量")
            c_op, c_time = col.get("操作员"), col.get("下发时间")
            tot = sys_cnt = act_cnt = 0
            sys_qty = act_qty = 0
            op = first_time = ""
            for r in rows:
                if not any(r):
                    continue
                tot += 1
                if not op and c_op is not None and r[c_op]:
                    op = str(r[c_op])
                if not first_time and c_time is not None and r[c_time]:
                    first_time = str(r[c_time])[:19]
                sv = str(r[cs] or "")
                av = str(r[ca] or "")
                hit_s = KEYWORD in sv
                hit_a = KEYWORD in av
                if hit_s:
                    sys_cnt += 1
                    if cq is not None:
                        try: sys_qty += int(float(r[cq] or 0))
                        except (TypeError, ValueError): pass
                if hit_a:
                    act_cnt += 1
                    if cqa is not None:
                        try: act_qty += int(float(r[cqa] or 0))
                        except (TypeError, ValueError): pass
            wb.close()
            if sys_cnt or act_cnt:
                results.append((task, first_time, op, tot, sys_cnt, sys_qty, act_cnt, act_qty))
            if i % 20 == 0 or i == len(files):
                log(f"进度 {i}/{len(files)}")
        except Exception as e:
            log(f"[WARN] {task}: 读取失败 {e}, 跳过")

    if not results:
        log(f"全部 {len(files)} 个任务中没有找到包含'{KEYWORD}'的记录")
        return 0

    results.sort(key=lambda t: max(t[4], t[6]), reverse=True)
    print("\n===== 含徽商品规的任务(按储位数降序) =====")
    print(f"{'任务号':<14}{'下发时间':<20}{'操作员':<8}{'总储位':>6}{'系统品规':>8}{'系统数量':>8}{'识别品规':>8}{'识别数量':>8}  标记")
    big = []
    for task, t, op, tot, sc, sq, ac, aq in results:
        ratio = max(sc, ac) / tot if tot else 0
        is_big = sc >= BIG_COUNT or ac >= BIG_COUNT or ratio >= BIG_RATIO
        if is_big:
            big.append(task)
        print(f"{task:<14}{t:<20}{op[:6]:<8}{tot:>6}{sc:>8}{sq:>8}{ac:>8}{aq:>8}  "
              f"{'★大量' if is_big else ''}({ratio:.0%})")

    print(f"\n汇总: 含徽商任务 {len(results)}/{len(files)}, "
          f"其中大量盘点(≥{BIG_COUNT}储位或≥{BIG_RATIO:.0%}) {len(big)} 个")
    if big:
        print("大量盘点任务号:", ", ".join(big))
    return 0

if __name__ == "__main__":
    sys.exit(main())
