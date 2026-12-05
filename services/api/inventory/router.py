"""
盘点任务路由
"""
import os
import json
import time
import asyncio
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, List, Set, Tuple, Optional

from fastapi import APIRouter, Request, BackgroundTasks, HTTPException, status, Body, Query
from fastapi.responses import JSONResponse, Response
import pandas as pd

from services.api.shared.config import (
    logger,
    project_root,
    ENABLE_BARCODE,
    DETECT_MODULE_AVAILABLE,
    BARCODE_MODULE_AVAILABLE,
    IS_SIM,
    ENABLE_DEBUG,
    ENABLE_VISUALIZATION,
)
from services.api.shared.models import (
    TaskStatus,
    BinLocationStatus,
    InventoryTaskProgress,
    ScanAndRecognizeRequest,
)
from services.api.shared.operation_log import log_operation
from services.api.shared.tobacco_resolver import get_tobacco_case_resolver
from services.api.shared.excel_writer import build_excel_data, write_excel

# 写入Excel后刷新历史任务索引缓存
def _invalidate_history_index():
    try:
        from services.api.history.router import invalidate_task_index
        invalidate_task_index()
    except Exception:
        pass  # 避免循环导入失败影响主流程

# 从 service.py 导入核心函数和状态存储
from services.api.inventory.service import (
    execute_inventory_workflow,
    get_task_state_storage,
    inventory_tasks,
    inventory_task_bins,
    inventory_task_details,
    abort_inventory_task,  # TODO: RCS cancel API 就位后，取消接口中将调用此函数
    continue_inventory_task,
    _active_bin_tracker,
    _get_next_task_no,
)
from services.api.robot.router import inject_cancel_end
from services.api.shared.websocket_manager import ws_manager
from services.api.inventory.task_state import on_server_startup, clear_task, get_running_tasks, _load as load_task_state
from services.api.shared.redis_queue import (
    flush_single_bin_queue_by_task,
    is_bin_completed,
    clear_task_sets,
)

from services.api.auth.router import get_user_info_from_token

# 条形码识别模块（条件导入）
if ENABLE_BARCODE and BARCODE_MODULE_AVAILABLE:
    from core.vision.barcode_recognizer import BarcodeRecognizer
else:
    BarcodeRecognizer = None

# 检测模块（条件导入）
if DETECT_MODULE_AVAILABLE:
    from core.detection import count_boxes
else:
    count_boxes = None

router = APIRouter(prefix="/api/inventory", tags=["inventory"])


# ==================== 任务号生成 ====================

@router.get("/next-task-no")
async def get_next_task_no():
    """获取下一个盘点任务号（服务端递增计数器，保证全局唯一无间隔）"""
    return {"taskNo": _get_next_task_no()}


# ==================== 品规垛型映射（前端展示用） ====================

@router.get("/spec-pile-types")
async def get_spec_pile_types():
    """品名 → 系统垛型(垛型_1)映射，供盘点结果页在品规下显示垛型小字"""
    from services.api.inventory.service import get_spec_pile_types as _load_map
    return {"code": 200, "data": {"pileTypes": _load_map()}}


# ==================== 用户进行中任务查询 ====================

@router.get("/running-task")
async def get_running_task(request: Request):
    """查询当前登录用户是否有运行中或已完成待确认的盘点任务，有则返回任务信息"""
    auth_token = request.headers.get("authToken")
    user_info = await get_user_info_from_token(auth_token) if auth_token else {}
    user_id = user_info.get("userId", "")
    if not user_id:
        return JSONResponse(status_code=200, content={"code": 200, "data": None})

    for task_no, task_status in inventory_tasks.items():
        # confirmed = 已确认，cancelled = 已取消，均不推送弹窗
        if task_status.status in ("running", "completed", "partial", "failed"):
            task_user_info = inventory_task_details.get(task_no, {}).get("userInfo", {})
            if task_user_info.get("userId") == user_id:
                return JSONResponse(
                    status_code=200,
                    content={
                        "code": 200,
                        "data": {
                            "taskNo": task_no,
                            "operatorName": task_user_info.get("userName", ""),
                            "startTime": task_status.start_time or "",
                            "totalBins": task_status.total_steps or 0,
                            "completedBins": task_status.current_step or 0,
                            "taskStatus": task_status.status,  # 用于前端区分弹窗文案
                        }
                    }
                )
    return JSONResponse(status_code=200, content={"code": 200, "data": None})


# ==================== 任务进度接口 ====================

# ===== 启动防抖 =====
# (2026-11-08) 卡顿期操作员/前端重复点击会生成连环任务(HS2026110803单日14个recount并发,
# RCS重复提交+网关负载雪崩)。同一(任务号,库位集合)在防抖窗口内重复启动时,
# 直接返回上次成功启动的任务信息, 不新建工作流。
_START_DEDUP: Dict[Tuple[str, Tuple[str, ...]], Tuple[float, Dict[str, Any]]] = {}
_START_DEDUP_SECONDS = 120


def _refresh_items_from_local_bins(inventory_items: list) -> Tuple[list, int]:
    """下发时用本地 bins_data.xlsx（= 最新一次同步的数据）刷新系统数量/品规。

    差异库位的"筛谁"用 04:00 基准(dynamic-diff)，但盘点差异核对的系统数量
    必须以最新同步数据为准——前端表格快照可能滞后(创建任务晚于最后一次同步)，
    这里按储位名称重读一遍。读取失败沿用前端传值，不阻断下发。
    """
    try:
        from openpyxl import load_workbook
        bins_path = project_root / "services" / "sim" / "lms" / "bins_data.xlsx"
        if not bins_path.exists():
            return inventory_items, 0
        wb = load_workbook(bins_path, read_only=True)
        ws = wb.active
        headers = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        idx = {h: i for i, h in enumerate(headers)}
        if "储位名称" not in idx:
            wb.close()
            return inventory_items, 0
        q_i, n_i = idx.get("数量(万支)"), idx.get("品规名称")
        by_bin = {}
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not any(row):
                continue
            name = row[idx["储位名称"]]
            if name:
                by_bin[str(name)] = row
        wb.close()
        hit = 0
        for it in inventory_items:
            row = by_bin.get(str(it.get("locationName", "")))
            if row is None:
                continue
            if q_i is not None:
                try:
                    it["systemQuantity"] = int(float(row[q_i] or 0))
                except (TypeError, ValueError):
                    pass
            if n_i is not None and row[n_i]:
                it["productName"] = str(row[n_i])
            hit += 1
        return inventory_items, hit
    except Exception as e:
        logger.warning(f"[下发校准] 系统数量重读失败(沿用前端值): {e}")
        return inventory_items, 0


@router.get("/dynamic-diff")
async def get_dynamic_diff():
    """动态盘点：读取 WMS 实时库存，筛出 inTime(入库时间) 距当前 24 小时以内的库位。

    (2026-12-05 改版) 原"04:00基准快照 vs 实时全字段对比"改为"inTime 滚动24小时窗口"：
    inTime 是分库位真实入库时间(不动则不变)，任何库位当天有过入库动作 inTime 即刷新，
    数量/品规即使净零(进出相抵)也能被时间戳暴露。省掉基准文件依赖与 4 点定时耦合。
    注意口径: 纯出库(当天只有出库没有入库)的库位 inTime 不变, 不在本清单内。
    """
    from datetime import datetime, timedelta

    # 拉一次 WMS 实时数据（HTTP 30s 超时；挪线程池，避免阻塞事件循环）
    try:
        from services.sim.lms.fetch_wms_stock import fetch_wms_stock as _fetch_wms
        fresh_items = await asyncio.to_thread(_fetch_wms)
    except Exception as e:
        msg = f"WMS 实时数据拉取失败: {e}"
        if IS_SIM:
            msg += "（当前为模拟模式，本功能仅支持真实模式）"
        return JSONResponse(
            status_code=502, content={"code": 502, "message": msg, "data": None}
        )
    if not fresh_items:
        return JSONResponse(
            status_code=502, content={"code": 502, "message": "WMS 返回空数据", "data": None}
        )

    now = datetime.now()
    cutoff = now - timedelta(hours=24)
    diff_bins = []
    for it in fresh_items:
        raw = str(it.get("inTime") or "-").strip()
        if not raw or raw == "-":
            continue
        try:
            t = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if t >= cutoff:
            diff_bins.append({
                "bin": str(it.get("binName", "")),
                "changes": [{"field": "inTime", "old": "", "new": raw}],
            })

    total = len(diff_bins)
    logger.info(
        f"[动态盘点] inTime滚动24h窗口(截止{cutoff.strftime('%m-%d %H:%M')}): "
        f"实时{len(fresh_items)}位 → 有入库动作 {total} 位"
    )
    return {
        "code": 200,
        "message": "ok",
        "data": {
            "baselineTime": cutoff.strftime("%Y-%m-%d %H:%M"),
            "baselineCount": len(fresh_items),
            "freshCount": len(fresh_items),
            "diffBins": diff_bins,
            "newBins": [],
            "removedBins": [],
            "totalChanged": total,
        },
    }


@router.post("/save-results")
async def save_inventory_results(request: Request):
    """保存盘点结果并生成Excel文件"""
    try:
        data = await request.json()
        task_no = data.get("taskNo")
        inventory_results = data.get("inventoryResults", [])

        if not task_no:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="任务编号不能为空")

        if not inventory_results:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="盘点结果不能为空")

        # (2026-12-03) 系统侧数据不信任客户端: 换电脑确认/清单丢失时补齐, 防止空数据洗掉Excel系统列
        _backfill_results_from_server(task_no, inventory_results)

        logger.info(f"保存盘点结果: {task_no}, 共 {len(inventory_results)} 个储位")

        # 获取操作员信息
        user_info = data.get("userInfo", {})
        operator_name = user_info.get("userName", "")

        # 获取人工校准过的储位列表（点击对勾才记录，与品规检测结果无关）
        manual_calibrated: Set[str] = set(data.get("manualCalibratedLocations", []))
        # 兼容旧版 calibrationRecords（保留向后兼容）
        calibration_records: Dict[str, Dict[str, Any]] = data.get("calibrationRecords", {})

        # 定义输出目录（merge 和非 merge 路径都需要）
        output_dir = project_root / "output" / "history_data"
        output_dir.mkdir(parents=True, exist_ok=True)
        xlsx_file = output_dir / f"{task_no}.xlsx"

        # 是否为合并模式：merge=true 时读取现有文件，只更新传入的储位结果
        merge_mode = data.get("merge", False)

        if merge_mode and xlsx_file.exists():
            # 合并模式：读取现有数据，只更新传入的储位
            existing_df = pd.read_excel(xlsx_file, sheet_name='盘点结果')
            # 建立新结果映射：key=储位名称
            new_results_map = {}
            for result in inventory_results:
                bin_loc = result.get("binLocation", "")
                if bin_loc:
                    new_results_map[bin_loc] = result

            # 更新对应的行
            updated_rows = 0
            for idx, row in existing_df.iterrows():
                bin_loc = str(row.get("储位名称", ""))
                if bin_loc in new_results_map:
                    result = new_results_map[bin_loc]
                    is_manually_calibrated = (
                        bin_loc in manual_calibrated or
                        bool(calibration_records.get(bin_loc, {}).get("specModified")) or
                        bool(calibration_records.get(bin_loc, {}).get("quantityModified"))
                    )
                    mod_record = "人工修改" if is_manually_calibrated else ""
                    spec_name = result.get("specName") or result.get("productName", "")
                    actual_spec = result.get("actualSpec", "")
                    quantity_diff = result.get("difference", 0)
                    # 括号归一化比较：WMS 与烟箱表的全角/半角括号混用
                    _norm = lambda s: str(s or "").replace("（", "(").replace("）", ")")
                    if actual_spec and _norm(actual_spec) != _norm(spec_name) and actual_spec != "未识别":
                        diff_desc = "品规不一致"
                    elif actual_spec == "未识别":
                        diff_desc = "品规不一致"
                    elif quantity_diff != 0:
                        diff_desc = quantity_diff
                    else:
                        diff_desc = "一致"
                    existing_df.at[idx, "实际品规"] = result.get("actualSpec", "")
                    existing_df.at[idx, "库存数量"] = result.get("systemQuantity", 0)
                    existing_df.at[idx, "实际数量"] = result.get("actualQuantity", 1)
                    existing_df.at[idx, "差异"] = diff_desc
                    existing_df.at[idx, "修改记录"] = mod_record
                    # 手动保存时将有效状态提升为"有效"
                    existing_df.at[idx, "有效状态"] = "有效"
                    existing_df.at[idx, "照片1路径"] = result.get("photo3dPath", "")
                    existing_df.at[idx, "照片2路径"] = result.get("photoDepthPath", "")
                    existing_df.at[idx, "照片3路径"] = result.get("photoScan1Path", "")
                    existing_df.at[idx, "照片4路径"] = result.get("photoScan2Path", "")
                    updated_rows += 1
            # 手动合并确认：将所有行的有效状态提升为"有效"
            if "有效状态" in existing_df.columns:
                existing_df["有效状态"] = "有效"
            df = existing_df
            logger.info(f"合并保存：更新了 {updated_rows} 个储位")
        else:
            # 全新保存模式：使用共享工具函数构建 DataFrame
            df = build_excel_data(
                task_no=task_no,
                inventory_results=inventory_results,
                operator_name=operator_name,
                manual_calibrated=manual_calibrated,
                calibration_records=calibration_records,
                **_task_times_for_excel(task_no),
            )

        # 写入 Excel 文件
        write_excel(task_no, df, output_dir)
        _invalidate_history_index()  # 刷新历史任务索引缓存

        # 确认后标记任务状态为 confirmed，不再推送弹窗
        if task_no in inventory_tasks:
            inventory_tasks[task_no].status = "confirmed"
        clear_task(task_no)  # 同步清除 task_state.json，允许下发新任务

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "code": 200,
                "message": "保存成功",
                "data": {
                    "taskNo": task_no,
                    "xlsxFile": str(xlsx_file),
                    "xlsxUrl": f"/api/inventory/download-xlsx?taskNo={task_no}",
                    "count": len(inventory_results)
                }
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存盘点结果失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"保存盘点结果失败: {str(e)}"
        )


@router.get("/download-xlsx")
async def download_xlsx(taskNo: str):
    """下载Excel文件"""
    try:
        output_dir = project_root / "output" / "history_data"
        xlsx_file = output_dir / f"{taskNo}.xlsx"

        if not xlsx_file.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Excel文件不存在: {taskNo}.xlsx")

        with open(xlsx_file, "rb") as f:
            excel_data = f.read()

        return Response(
            content=excel_data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={taskNo}.xlsx"}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"下载Excel文件失败: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"下载Excel文件失败: {str(e)}")


@router.post("/update-bins-data")
async def update_bins_data(request: Request):
    """更新 bins_data.xlsx 中的数量和品规"""
    try:
        data = await request.json()
        inventory_items = data.get("inventoryItems", [])

        if not inventory_items:
            return {"code": 400, "message": "没有盘点数据"}

        bins_data_path = project_root / "services" / "sim" / "lms" / "bins_data.xlsx"
        category_file = project_root / "shared" / "data" / "烟箱信息汇总完整版.xlsx"

        if not bins_data_path.exists():
            return {"code": 500, "message": "bins_data.xlsx 文件不存在"}

        # 建立 品名→品规代码 的映射表（从品类汇总文件读取）
        name_to_code = {}
        if category_file.exists():
            try:
                import openpyxl
                cat_wb = openpyxl.load_workbook(category_file, read_only=True)
                cat_ws = cat_wb.active
                for row in cat_ws.iter_rows(min_row=2, values_only=True):
                    if row and row[0] and row[1]:
                        name_to_code[str(row[0]).strip()] = str(row[1]).strip()
                cat_wb.close()
            except Exception as ex:
                logger.warning(f"读取品类汇总文件失败，使用现有品规代码: {ex}")

        from openpyxl import load_workbook
        wb = load_workbook(bins_data_path)
        ws = wb.active

        # 准备待更新数据：key=储位名称, value={数量, 品规名称, 品规代码}
        location_to_data = {}
        for item in inventory_items:
            location_name = item.get("locationName") or item.get("binDesc")
            actual_quantity = item.get("actualQuantity")
            actual_spec = item.get("actualSpec") or item.get("tobaccoName") or item.get("productName")
            if location_name and actual_quantity is not None:
                # 查找对应品规代码
                spec_code = name_to_code.get(actual_spec, "") if actual_spec else ""
                location_to_data[location_name] = {
                    "quantity": actual_quantity,
                    "specName": actual_spec,
                    "specCode": spec_code,
                }

        updated_count = 0
        for row in range(2, ws.max_row + 1):
            location_name = ws.cell(row, 5).value  # Column E: 储位名称
            if location_name and location_name in location_to_data:
                item_data = location_to_data[location_name]
                ws.cell(row, 8).value = item_data["quantity"]  # Column H: 数量(万支)
                if item_data["specName"]:
                    ws.cell(row, 10).value = item_data["specName"]  # Column J: 品规名称
                    if item_data["specCode"]:
                        ws.cell(row, 9).value = item_data["specCode"]  # Column I: 品规代码
                updated_count += 1

        wb.save(bins_data_path)
        wb.close()

        return {"code": 200, "message": f"成功更新 {updated_count} 个储位的数量和品规", "data": {"updatedCount": updated_count}}

    except Exception as e:
        logger.error(f"更新 bins_data.xlsx 失败: {str(e)}")
        return {"code": 500, "message": f"更新失败: {str(e)}"}


@router.get("/get-local-bins")
async def get_local_bins():
    """从本地 bins_data.xlsx 读取储位数据（用于模拟模式）"""
    try:
        bins_data_path = project_root / "services" / "sim" / "lms" / "bins_data.xlsx"

        if not bins_data_path.exists():
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"code": 404, "message": "bins_data.xlsx 文件不存在", "data": []}
            )

        from openpyxl import load_workbook
        wb = load_workbook(bins_data_path, read_only=True)
        ws = wb.active

        # 读取表头
        headers = [cell.value for cell in ws[1]]

        bins_list = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not any(row):  # 跳过空行
                continue

            row_dict = {headers[i]: row[i] for i in range(min(len(headers), len(row)))}

            # 构建与 LMS 接口兼容的数据格式
            bin_item = {
                "whCode": row_dict.get("仓库编码", ""),
                "areaCode": row_dict.get("区域编码", ""),
                "areaName": row_dict.get("区域名称", ""),
                "binCode": row_dict.get("储位编码", ""),
                "binDesc": row_dict.get("储位名称", ""),
                "maxQty": row_dict.get("最大数量", 0),
                "binStatus": row_dict.get("储位状态", ""),
                "tobaccoQty": row_dict.get("数量(万支)", 0) or 0,
                "tobaccoCode": row_dict.get("烟草编码", ""),
                "tobaccoName": row_dict.get("品规名称", ""),
                "rcsCode": row_dict.get("RCS编码", ""),
            }
            bins_list.append(bin_item)

        wb.close()

        logger.info(f"从本地文件读取 {len(bins_list)} 条储位数据")
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"code": 200, "message": "获取本地储位数据成功", "data": bins_list}
        )

    except Exception as e:
        logger.error(f"读取本地储位数据失败: {str(e)}")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"code": 500, "message": f"读取失败: {str(e)}", "data": []}
        )


# ==================== 取消任务接口 ====================

@router.post("/cancel-inventory")
async def cancel_inventory(taskNo: str = Query(..., description="任务编号")):
    """取消盘点任务"""
    robot_task_code = ""
    was_completed = False
    user_info_data = {}

    # 无论任务是否在内存中，都尝试从文件中清除
    clear_task(taskNo)

    if taskNo in inventory_tasks:
        robot_task_code = inventory_tasks[taskNo].robot_task_code or ""
        current_status = inventory_tasks[taskNo].status
        user_info_data = inventory_task_details.get(taskNo, {}).get("userInfo", {})

        # 判断任务是否已执行完毕：执行完毕的取消写入无效记录，未执行完毕的不记录
        if current_status in ("completed", "partial", "failed"):
            was_completed = True
            inventory_results = inventory_task_details.get(taskNo, {}).get("inventoryResults", [])
            if inventory_results:
                operator_name = user_info_data.get("userName", "")
                output_dir = project_root / "output" / "history_data"
                output_dir.mkdir(parents=True, exist_ok=True)
                df = build_excel_data(
                    task_no=taskNo,
                    inventory_results=inventory_results,
                    operator_name=operator_name,
                    is_valid=False,
                    **_task_times_for_excel(taskNo),
                )
                write_excel(taskNo, df, output_dir)
                _invalidate_history_index()  # 刷新历史任务索引缓存
                logger.info(f"盘点已完成但未确认，取消时写入无效记录: {taskNo}")
            # 已完成的任务取消后从内存中清除
            inventory_tasks.pop(taskNo, None)
            inventory_task_details.pop(taskNo, None)
            inventory_task_bins.pop(taskNo, None)
        elif current_status == "running":
            # 执行中取消：设状态为 cancelled，workflow 循环会在下次迭代检测到并自然退出
            inventory_tasks[taskNo].status = "cancelled"
            inventory_tasks[taskNo].end_time = datetime.now().isoformat()
            logger.info(f"任务已取消: {taskNo}（执行中取消，workflow 将自然退出）")
        else:
            # 其他中间状态（pending/interrupted）：直接清除
            inventory_tasks.pop(taskNo, None)
            inventory_task_details.pop(taskNo, None)
            inventory_task_bins.pop(taskNo, None)

        # 广播任务取消通知
        await ws_manager.broadcast_task_event(
            "task_cancelled",
            taskNo,
            {
                "taskNo": taskNo,
                "operatorName": user_info_data.get("userName", ""),
            }
        )
    else:
        logger.info(f"任务不在内存中，仅清除 task_state.json 中的记录: {taskNo}")

    # 新模式（逐个下发）：tracker 只存当前下发的那个 bin
    # 注入假 END 唤醒 wait_for_robot_status，立即退出 workflow 循环
    tracker = _active_bin_tracker.get(taskNo)
    if tracker:
        bin_to_code = tracker.get("bin_to_task_code", {})
        # 找到未收到 END 的 bin（当前正在等待或刚下发的）
        for bin_loc, rt_code in bin_to_code.items():
            if not is_bin_completed(taskNo, "rcs_completed", bin_loc):
                # 发 continue 让 AMR 离开当前 bin，避免被锁死
                try:
                    await continue_inventory_task(is_sim=IS_SIM, robot_task_code=rt_code)
                    logger.info(f"[取消] continue 已发送: bin={bin_loc}, rt_code={rt_code}")
                except Exception as e:
                    logger.error(f"[取消] continue 发送失败: bin={bin_loc}, error={e}")
                # 注入假 END，唤醒 wait_for_robot_status，立即退出 workflow
                inject_cancel_end(bin_loc, rt_code, taskNo)
        _active_bin_tracker.pop(taskNo, None)

    # 清空 worker 队列中属于本任务的所有条目
    flushed = flush_single_bin_queue_by_task(taskNo)
    logger.info(f"[取消] 清空 worker 队列: task={taskNo}, 清空 {flushed} 条")

    # 清空 gateway 内存中的 bin 状态，避免 resume 时残留
    if taskNo in inventory_task_bins:
        inventory_task_bins[taskNo].clear()

    # 清空 RCS 和 worker 完成状态集合
    clear_task_sets(taskNo)
    logger.info(f"[取消] 清空任务集合: task={taskNo}")

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"code": 200, "message": "任务已取消", "data": None}
    )


# ==================== Gateway 启动时处理中断任务 ====================

@router.on_event("startup")
async def startup_event():
    on_server_startup()
