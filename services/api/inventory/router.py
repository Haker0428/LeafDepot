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
    """动态盘点：对比当日 04:00 WMS 基准快照与 WMS 实时库存，返回有差异的库位。

    背景（省局要求当日有库位变动的必须盘点）：原"对比上一工作日最终数据、
    按净变化筛选"的口径，对同品规不同批次当日进出数量相抵的库位净变化为零，
    造成漏盘。改为：每日 04:00 定时任务在刷新 bins_data.xlsx 的同时落一份
    WMS 原始快照(bins_baseline_raw.json，见 fetch_wms_stock.py --baseline)，
    本接口现场再拉一次 WMS 数据，与基准逐储位全字段对比——数量/品规/状态/
    批次等任何字段变动、新增、消失的储位都算"当日有变动"。

    注意：本接口只读不改，不覆盖 bins_data.xlsx（基准不受白天手动同步影响，
    手动 /sync-wms 不写基准）。
    """
    baseline_file = project_root / "services" / "sim" / "lms" / "bins_baseline_raw.json"
    if not baseline_file.exists():
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "code": 404,
                "message": "缺少当日基准数据（bins_baseline_raw.json 不存在）。"
                           "需部署新版后由每日 04:00 定时任务生成，首次使用请手动执行一次 "
                           "daily_task.sh 或等次日凌晨自动生成。",
                "data": None,
            },
        )
    try:
        baseline = json.loads(baseline_file.read_text(encoding="utf-8"))
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"code": 500, "message": f"基准快照读取失败: {e}", "data": None},
        )
    base_items = baseline.get("items", [])
    if not base_items:
        return JSONResponse(
            status_code=500,
            content={"code": 500, "message": "基准快照为空，无法对比", "data": None},
        )

    # 现场再拉一次 WMS 实时数据（HTTP 30s 超时；挪线程池，避免阻塞事件循环）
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
            status_code=502, content={"code": 502, "message": "WMS 返回空数据，无法对比", "data": None}
        )

    # 字段对比口径：WMS item 全字段，但剔除名字含 time/date 的易变字段，
    # 避免时间戳类字段导致所有储位都被判为有差异
    def _item_fields(item: dict) -> dict:
        return {
            k: "" if v is None else str(v)
            for k, v in item.items()
            if "time" not in k.lower() and "date" not in k.lower()
        }

    base_map = {str(it.get("binName", "")): _item_fields(it) for it in base_items}
    fresh_map = {str(it.get("binName", "")): _item_fields(it) for it in fresh_items}

    diff_bins, new_bins, removed_bins = [], [], []
    for b in sorted(set(base_map) | set(fresh_map)):
        if b not in fresh_map:
            removed_bins.append(b)
            continue
        if b not in base_map:
            new_bins.append(b)
            continue
        old_f, new_f = base_map[b], fresh_map[b]
        changes = [
            {"field": k, "old": old_f.get(k, ""), "new": new_f.get(k, "")}
            for k in sorted(set(old_f) | set(new_f))
            if old_f.get(k, "") != new_f.get(k, "")
        ]
        if changes:
            diff_bins.append({"bin": b, "changes": changes})

    total = len(diff_bins) + len(new_bins) + len(removed_bins)
    logger.info(
        f"[动态盘点] 基准 {baseline.get('fetchedAt', '?')} 共{len(base_items)}位, "
        f"实时{len(fresh_items)}位 → 变动{len(diff_bins)} 新增{len(new_bins)} 消失{len(removed_bins)}"
    )
    return {
        "code": 200,
        "message": "ok",
        "data": {
            "baselineTime": baseline.get("fetchedAt", ""),
            "baselineCount": len(base_items),
            "freshCount": len(fresh_items),
            "diffBins": diff_bins,
            "newBins": new_bins,
            "removedBins": removed_bins,
            "totalChanged": total,
        },
    }


@router.post("/start-inventory")
async def start_inventory(request: Request, background_tasks: BackgroundTasks):
    """启动盘点任务，接收任务编号和储位名称列表"""
    try:
        data = await request.json()
        task_no = data.get("taskNo") or _get_next_task_no()
        bin_locations = data.get("binLocations", [])
        is_sim = IS_SIM  # 使用配置文件中的值
        inventory_items = data.get("inventoryItems", [])
        # 重新盘点时使用独立的临时任务号，避免覆盖原任务状态
        recount_task_id = data.get("recountTaskId")
        storage_key = recount_task_id if recount_task_id else task_no

        if not task_no or not bin_locations:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="任务编号和储位名称列表不能为空"
            )

        logger.info(f"启动盘点任务: {task_no}, 包含 {len(bin_locations)} 个储位, 模拟模式: {is_sim}, 存储键: {storage_key}")

        # 启动防抖: 窗口内同(任务号,库位集合)的重复下发直接返回已有任务
        dedup_key = (str(task_no), tuple(sorted(set(bin_locations))))
        dedup_hit = _START_DEDUP.get(dedup_key)
        if dedup_hit and time.time() - dedup_hit[0] < _START_DEDUP_SECONDS:
            logger.warning(
                f"[启动防抖] {_START_DEDUP_SECONDS}秒内重复启动 {task_no}, "
                f"返回已有任务: {dedup_hit[1].get('actualTaskNo')}"
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "code": 200,
                    "message": f"任务已启动过，{_START_DEDUP_SECONDS}秒内请勿重复下发（防抖）",
                    "data": {**dedup_hit[1], "deduplicated": True},
                },
            )

        # 重新盘点的独立任务号不受"任务已在执行中"检查影响
        if not recount_task_id:
            # 已取消的任务，清除内存状态，允许重新下发
            if task_no in inventory_tasks and inventory_tasks[task_no].status == "cancelled":
                inventory_tasks.pop(task_no, None)
                inventory_task_details.pop(task_no, None)
                inventory_task_bins.pop(task_no, None)

        # 保存原始盘点项信息（使用存储键）
        # (2026-11-28) 下发时按本地 bins_data.xlsx(最新同步数据)重读系统数量/品规,
        # 避免前端表格快照滞后导致差异核对用旧系统值
        inventory_items, _refreshed = _refresh_items_from_local_bins(inventory_items)
        if inventory_items:
            logger.info(
                f"[下发校准] 系统数量按最新同步数据重读: {_refreshed}/{len(inventory_items)} 条命中"
            )
        if storage_key not in inventory_task_details:
            inventory_task_details[storage_key] = {}
        inventory_task_details[storage_key]["inventoryItems"] = inventory_items

        # 记录盘点任务启动
        auth_token = request.headers.get("authToken")
        logger.info(f"收到 authToken: {auth_token}")
        user_info = await get_user_info_from_token(auth_token) if auth_token else {}
        logger.info(f"获取到的 user_info: {user_info}")

        # ===== 全局并发检查：不允许两个盘点任务同时运行 =====
        # (2026-11-08) 重新盘点不再完全豁免: 有任务 running 时同样拦截——此前豁免导致
        # 卡顿期重复点击生成连环 recount(HS2026110803 单日14个并发, RCS重复提交+网关负载雪崩);
        # 保留 completed/partial 不拦截 recount(否则无法对已完成任务重盘), 普通任务维持原语义。
        if not recount_task_id:
            BLOCKED_STATUSES = {"running", "completed", "partial"}
        else:
            BLOCKED_STATUSES = {"running"}

        # 检查1: 内存中的 inventory_tasks
        for running_task_no, task_status in inventory_tasks.items():
            if task_status.status in BLOCKED_STATUSES:
                running_user_info = inventory_task_details.get(running_task_no, {}).get("userInfo", {})
                operator_name = running_user_info.get("userName", "未知")
                operator_id = running_user_info.get("userId", "")
                start_time = task_status.start_time or ""
                if task_status.status == "running":
                    conflict_msg = (
                        f"有其他盘点任务正在进行中（任务号: {running_task_no}，"
                        f"操作人: {operator_name}{f'（{operator_id}）' if operator_id else ''}，"
                        f"开始时间: {start_time}），请等待该任务结束后再下发新任务。"
                    )
                else:
                    conflict_msg = (
                        f"存在未确认的盘点任务（任务号: {running_task_no}，状态: {task_status.status}），"
                        f"请先确认或取消该任务后再下发新任务。"
                    )
                logger.warning(f"[并发冲突] 用户 {user_info.get('userName','未知')} 试图下发任务 {task_no}，"
                               f"但任务 {running_task_no} 状态为 {task_status.status}")
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": 409,
                        "message": conflict_msg,
                        "data": {
                            "runningTaskNo": running_task_no,
                            "operatorName": operator_name,
                            "operatorId": operator_id,
                            "startTime": start_time,
                        }
                    }
                )

        # 检查2: task_state.json 中的未完成任务
        task_state_data = load_task_state()
        for task_no_check, task_info in task_state_data.items():
            task_status = task_info.get("status", "")
            if task_status in BLOCKED_STATUSES:
                if task_status == "running":
                    conflict_msg = (
                        f"有其他盘点任务正在进行中（任务号: {task_no_check}），"
                        f"请等待该任务结束后再下发新任务。"
                    )
                else:
                    conflict_msg = (
                        f"存在未确认的盘点任务（任务号: {task_no_check}，状态: {task_status}），"
                        f"请先确认或取消该任务后再下发新任务。"
                    )
                logger.warning(f"[并发冲突] 用户 {user_info.get('userName','未知')} 试图下发任务 {task_no}，"
                               f"但 task_state.json 中任务 {task_no_check} 状态为 {task_status}")
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": 409,
                        "message": conflict_msg,
                        "data": {
                            "runningTaskNo": task_no_check,
                        }
                    }
                )

        # 保存用户信息到任务详情，供后台任务使用
        inventory_task_details[storage_key]["userInfo"] = user_info
        # 同时记录原始任务号（用于合并保存）
        inventory_task_details[storage_key]["originalTaskNo"] = task_no

        log_operation(
            operation_type="inventory",
            action="启动盘点任务",
            user_id=user_info.get("userId"),
            user_name=user_info.get("userName"),
            target=task_no,
            status="running",
            details={
                "task_no": task_no,
                "bin_locations": bin_locations,
                "bin_count": len(bin_locations),
                "is_sim": is_sim
            }
        )

        # 广播任务运行事件，通知所有在线用户
        asyncio.create_task(ws_manager.broadcast_task_event(
            event="task_running",
            task_no=task_no,
            data={
                "userId": user_info.get("userId", ""),
                "userName": user_info.get("userName", ""),
                "totalBins": len(bin_locations),
                "startTime": datetime.now().isoformat(),
            }
        ))

        # 在后台异步执行盘点任务
        background_tasks.add_task(
            execute_inventory_workflow,
            task_no=storage_key,  # 使用存储键，避免与原任务冲突
            bin_locations=bin_locations,
            is_sim=is_sim
        )

        # 登记防抖(启动成功后): 窗口内同(任务号,库位集合)重复启动将直接返回本任务
        _START_DEDUP[dedup_key] = (time.time(), {
            "taskNo": task_no,
            "actualTaskNo": storage_key,
            "bin_locations": bin_locations,
            "is_sim": is_sim,
        })

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "code": 200,
                "message": "盘点任务已启动",
                "data": {
                    "taskNo": task_no,
                    "actualTaskNo": storage_key,  # 返回实际用于轮询的任务号
                    "bin_locations": bin_locations,
                    "is_sim": is_sim
                }
            }
        )

    except Exception as e:
        logger.error(f"启动盘点任务失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"启动盘点任务失败: {str(e)}"
        )


@router.get("/progress")
async def get_inventory_progress(taskNo: str):
    """获取盘点任务进度"""
    try:
        if taskNo not in inventory_tasks:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={
                    "code": 404,
                    "message": "任务不存在",
                    "data": None
                }
            )

        task_status = inventory_tasks[taskNo]
        bin_statuses = inventory_task_bins.get(taskNo, [])

        # RCS END 收到后立即计数（rcs_completed），worker 检测完再追加（worker_completed）
        # 取两者的较大值，前端在整个过程中都能看到实时进度
        from services.api.shared.redis_queue import get_completed_count
        rcs_done = get_completed_count(taskNo, "rcs_completed")
        worker_done = get_completed_count(taskNo, "worker_completed")
        completed_count = max(rcs_done, worker_done)
        if completed_count == 0:
            completed_count = sum(1 for bin in bin_statuses if bin.status == "completed")
        progress_percentage = (completed_count / task_status.total_steps * 100) if task_status.total_steps > 0 else 0

        progress_data = InventoryTaskProgress(
            task_no=task_status.task_no,
            status=task_status.status,
            current_step=completed_count,
            total_steps=task_status.total_steps,
            progress_percentage=round(progress_percentage, 2),
            bin_locations=bin_statuses,
            start_time=task_status.start_time,
            end_time=task_status.end_time
        )

        # 任务失败时附带错误类型，便于前端展示错误弹窗
        response_data = progress_data.dict()
        if task_status.status == "failed":
            response_data["error_type"] = task_status.error_type or "other"
            response_data["message"] = task_status.error_message or "任务失败"

        # 返回 manifest（inventoryItems），便于前端 resume 时恢复取消按钮
        task_details = inventory_task_details.get(taskNo, {})
        if task_details.get("inventoryItems"):
            response_data["inventoryItems"] = task_details["inventoryItems"]

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "code": 200,
                "message": "获取进度成功",
                "data": response_data
            }
        )
    except Exception as e:
        logger.error(f"获取任务进度失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取任务进度失败: {str(e)}"
        )


@router.get("/results")
async def get_inventory_results(taskNo: str):
    """获取盘点任务的完整结果"""
    try:
        if taskNo not in inventory_tasks:
            # 内存中没有，可能是 gateway 重启后任务被清空，尝试从 Excel 文件恢复
            xlsx_file = project_root / "output" / "history_data" / f"{taskNo}.xlsx"
            if xlsx_file.exists():
                try:
                    import pandas as pd
                    df = pd.read_excel(xlsx_file, sheet_name='盘点结果')
                    inventory_results = []
                    for _, row in df.iterrows():
                        inventory_results.append({
                            "binLocation": row.get("储位名称", ""),
                            "actualQuantity": row.get("实际数量"),
                            "actualSpec": row.get("实际品规", "未识别"),
                            "photo3dPath": row.get("照片1路径", ""),
                            "photoDepthPath": row.get("照片2路径", ""),
                            "photoScan1Path": row.get("照片3路径", ""),
                            "photoScan2Path": row.get("照片4路径", ""),
                            "status": "成功" if row.get("有效状态") == "有效" else "异常",
                            "specName": row.get("品规名称", ""),
                            "systemQuantity": row.get("库存数量", 0),
                            "difference": row.get("差异", 0),
                        })
                    return JSONResponse(
                        status_code=status.HTTP_200_OK,
                        content={
                            "code": 200,
                            "message": "从历史Excel恢复结果",
                            "data": {
                                "taskNo": taskNo,
                                "status": "partial",
                                "inventoryResults": inventory_results
                            }
                        }
                    )
                except Exception as ex:
                    logger.warning(f"从Excel恢复结果失败: {ex}")
            return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={
                        "code": 404,
                        "message": "任务不存在",
                        "data": None
                    }
                )

        task_status = inventory_tasks[taskNo]

        if task_status.status == "failed":
            # 全部库位失败时，携带错误信息返回
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "code": 200,
                    "message": task_status.error_message or "任务失败",
                    "errorType": task_status.error_type or "other",
                    "data": {
                        "taskNo": taskNo,
                        "status": task_status.status,
                        "currentStep": task_status.current_step,
                        "totalSteps": task_status.total_steps,
                        "inventoryResults": []
                    }
                }
            )

        # completed 或 partial：返回已收集到的结果
        inventory_results = []
        if taskNo in inventory_task_details and "inventoryResults" in inventory_task_details[taskNo]:
            inventory_results = inventory_task_details[taskNo]["inventoryResults"]

        if task_status.status == "completed":
            message = "获取盘点结果成功"
        elif task_status.status == "partial":
            message = "部分库位盘点完成"
        elif task_status.status == "running":
            message = "盘点进行中"
        else:
            message = "任务已结束"
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "code": 200,
                "message": message,
                "data": {
                    "taskNo": taskNo,
                    "status": task_status.status,
                    "inventoryResults": inventory_results
                }
            }
        )
    except Exception as e:
        logger.error(f"获取盘点结果失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取盘点结果失败: {str(e)}"
        )


@router.get("/image")
async def get_inventory_image(
    taskNo: str,
    binLocation: str,
    cameraType: str,
    filename: str,
    source: str = "output"
):
    """获取盘点任务中的图片"""
    try:
        if source == "capture_img":
            image_path = project_root / "capture_img" / taskNo / binLocation / cameraType / filename
        else:
            image_path = project_root / "output" / taskNo / binLocation / cameraType / filename

        if not image_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"图片不存在: {filename} (路径: {image_path})"
            )

        with open(image_path, "rb") as f:
            image_data = f.read()

        media_type = "image/jpeg"
        if filename.endswith(".png"):
            media_type = "image/png"
        elif filename.endswith(".bmp"):
            media_type = "image/bmp"

        return Response(content=image_data, media_type=media_type)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取图片失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取图片失败: {str(e)}"
        )


@router.get("/task-detail")
async def get_task_detail(taskNo: str, binLocation: str):
    """获取任务的详细信息"""
    try:
        storage = get_task_state_storage()
        task_details = storage["details"]

        if taskNo in task_details and binLocation in task_details[taskNo]:
            detail = task_details[taskNo][binLocation]
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "code": 200,
                    "message": "获取任务详情成功",
                    "data": detail
                }
            )
        else:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={
                    "code": 404,
                    "message": "任务详情不存在",
                    "data": None
                }
            )

    except Exception as e:
        logger.error(f"获取任务详情失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取任务详情失败: {str(e)}"
        )


@router.post("/scan-and-recognize")
async def scan_and_recognize(request: ScanAndRecognizeRequest = Body(...)):
    """扫码+识别接口"""
    try:
        image_path = f"{request.taskNo}/{request.binLocation}/3d_camera/"
        image_dir = project_root / "capture_img" / image_path

        recognition_time = datetime.now().isoformat()
        results = {
            "taskNo": request.taskNo,
            "binLocation": request.binLocation,
            "recognition_time": recognition_time,
            "detect_result": None,
            "barcode_result": None,
            "photos": []
        }

        # 查找照片
        try:
            photos = []
            image_extensions = ['.jpg', '.jpeg', '.png', '.bmp']

            if image_dir.exists():
                for ext in image_extensions:
                    for common_name in ['main', 'MAIN', 'raw', 'RAW', 'image', 'IMAGE']:
                        main_file = image_dir / f"{common_name}{ext}"
                        if main_file.exists():
                            relative_path = f"{request.taskNo}/{request.binLocation}/3d_camera/{common_name.upper()}{ext}"
                            photos.append(f"/{relative_path}")
                            break
                    if photos:
                        break

            results["photos"] = photos
        except Exception as e:
            logger.error(f"查找照片路径失败: {str(e)}")
            results["photos"] = []

        # Barcode 模块（处理 scan_camera_1 和 scan_camera_2）
        detected_pile_id = request.pile_id
        scan_dir_1 = image_dir.parent / "scan_camera_1"
        scan_dir_2 = image_dir.parent / "scan_camera_2"
        if ENABLE_BARCODE and BARCODE_MODULE_AVAILABLE and BarcodeRecognizer:
            try:
                recognizer = BarcodeRecognizer(code_type=request.code_type)
                all_barcode_results = []
                for scan_dir in [scan_dir_1, scan_dir_2]:
                    if scan_dir.exists():
                        barcode_results = recognizer.process_folder(input_dir=str(scan_dir))
                        all_barcode_results.extend(barcode_results)
                resolver = get_tobacco_case_resolver()

                resolved_info = None
                for br in all_barcode_results:
                    # 从 recognizer 结果中提取真正的条码字符串
                    raw = br.get('output')
                    barcode_text = None
                    if raw:
                        try:
                            data = json.loads(raw)
                            for session in data.get('sessions', []):
                                for bc in session.get('barcodes', []):
                                    if bc.get('text'):
                                        barcode_text = bc['text']
                                        break
                                if barcode_text:
                                    break
                        except Exception:
                            pass
                    if not barcode_text:
                        barcode_text = br.get('text')
                    if barcode_text:
                        resolved_info = resolver.resolve(barcode_text)
                        if resolved_info['success']:
                            break

                if resolved_info and resolved_info['success']:
                    detected_pile_id = resolved_info['pile_id']
                    results["barcode_result"] = {
                        "image_path": str(scan_dir_1),
                        "code_type": request.code_type,
                        "six_digit_code": resolved_info['six_digit_code'],
                        "stack_type_1": resolved_info['stack_type_1'],
                        "product_name": resolved_info['product_name'],
                        "tobacco_code": resolved_info['tobacco_code'],
                        "mapped_pile_id": detected_pile_id,
                        "total_images": len(all_barcode_results),
                        "status": "success"
                    }
                else:
                    results["barcode_result"] = {
                        "image_path": str(scan_dir_1),
                        "status": "no_match",
                        "message": "条码识别成功但未匹配到烟箱信息"
                    }
            except Exception as e:
                logger.error(f"Barcode模块识别失败: {str(e)}")
                results["barcode_result"] = {"status": "failed", "error": str(e)}
        else:
            results["barcode_result"] = {"status": "disabled"}

        # Detect 模块
        if DETECT_MODULE_AVAILABLE and count_boxes:
            try:
                if not image_dir.exists() or not image_dir.is_dir():
                    return JSONResponse(
                        status_code=status.HTTP_200_OK,
                        content={"code": 200, "message": "图片目录不存在", "data": results}
                    )

                image_files = []
                image_extensions = ['.jpg', '.jpeg', '.png', '.bmp']
                for name in ['main', 'raw', 'image']:
                    for ext in image_extensions:
                        common_file = image_dir / f"{name}{ext}"
                        if common_file.exists():
                            image_files.append(common_file)
                            break
                    if image_files:
                        break

                if not image_files:
                    for ext in image_extensions:
                        image_files.extend(list(image_dir.glob(f"*{ext}")))
                        if image_files:
                            break

                if image_files:
                    debug_output_dir = project_root / "debug" / request.taskNo / request.binLocation
                    debug_output_dir.mkdir(parents=True, exist_ok=True)

                    depth_path = image_dir / "depth.jpg"
                    total_count = count_boxes(
                        image_path=str(image_files[0]),
                        pile_id=detected_pile_id,
                        depth_image_path=str(depth_path) if depth_path.exists() else None,
                        enable_debug=ENABLE_DEBUG,
                        enable_visualization=ENABLE_VISUALIZATION,
                        output_dir=str(debug_output_dir)
                    )

                    results["detect_result"] = {
                        "image_path": str(image_files[0]),
                        "pile_id": detected_pile_id,
                        "total_count": total_count,
                        "status": "success"
                    }
            except Exception as e:
                logger.error(f"Detect模块识别失败: {str(e)}")
                results["detect_result"] = {"status": "failed", "error": str(e)}

        # 更新任务状态
        storage = get_task_state_storage()
        task_bins = storage["bins"]
        task_details = storage["details"]

        if request.taskNo in task_bins:
            for bin_status in task_bins[request.taskNo]:
                if bin_status.bin_location == request.binLocation:
                    bin_status.detect_result = results["detect_result"]
                    bin_status.barcode_result = results["barcode_result"]
                    bin_status.recognition_time = recognition_time
                    break

        if request.taskNo not in task_details:
            task_details[request.taskNo] = {}
        if request.binLocation not in task_details[request.taskNo]:
            task_details[request.taskNo][request.binLocation] = {}
        task_details[request.taskNo][request.binLocation]["recognition"] = results

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"code": 200, "message": "扫码+识别执行完成", "data": results}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"扫码+识别失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"扫码+识别失败: {str(e)}"
        )


@router.get("/recognition-result")
async def get_recognition_result(taskNo: str, binLocation: str):
    """读取识别结果接口"""
    try:
        storage = get_task_state_storage()
        task_bins = storage["bins"]
        task_details = storage["details"]

        result_data = {
            "taskNo": taskNo,
            "binLocation": binLocation,
            "detect_result": None,
            "barcode_result": None,
            "recognition_time": None
        }

        if taskNo in task_bins:
            for bin_status in task_bins[taskNo]:
                if bin_status.bin_location == binLocation:
                    result_data["detect_result"] = bin_status.detect_result
                    result_data["barcode_result"] = bin_status.barcode_result
                    result_data["recognition_time"] = bin_status.recognition_time
                    break

        if not result_data["detect_result"] and taskNo in task_details:
            if binLocation in task_details[taskNo]:
                recognition_data = task_details[taskNo][binLocation].get("recognition")
                if recognition_data:
                    result_data["detect_result"] = recognition_data.get("detect_result")
                    result_data["barcode_result"] = recognition_data.get("barcode_result")
                    result_data["recognition_time"] = recognition_data.get("recognition_time")

        if not result_data["detect_result"] and not result_data["barcode_result"]:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"code": 404, "message": "识别结果不存在", "data": None}
            )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"code": 200, "message": "获取识别结果成功", "data": result_data}
        )

    except Exception as e:
        logger.error(f"获取识别结果失败: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取识别结果失败: {str(e)}"
        )


def _backfill_results_from_server(task_no: str, inventory_results: list) -> int:
    """确认保存时补齐客户端行缺失的系统数据(specName/systemQuantity)。

    (2026-12-03) HS2026120206 事故: A电脑下发、B电脑确认——任务清单(localStorage 的
    currentTaskManifest)只存在下发电脑的浏览器里, B电脑组装的结果行只有实际侧数据,
    /save-results 全量重建Excel把 品规名称/库存数量 全洗成 None/0。
    系统侧数据一律以服务端为准: 先用下发时存的 inventoryItems(已经下发校准),
    缺的再读 bins_data 兜底。返回补齐的行数。
    """
    if not inventory_results:
        return 0
    items_by_bin = {}
    for it in (inventory_task_details.get(task_no) or {}).get("inventoryItems", []) or []:
        loc = str(it.get("locationName", "")).strip()
        if loc:
            items_by_bin[loc] = it

    bins_by_name = {}
    try:
        from openpyxl import load_workbook
        bins_path = project_root / "services" / "sim" / "lms" / "bins_data.xlsx"
        if bins_path.exists():
            wb = load_workbook(bins_path, read_only=True)
            ws = wb.active
            headers = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
            idx = {h: i for i, h in enumerate(headers)}
            if "储位名称" in idx:
                qi, pi = idx.get("数量(万支)"), idx.get("品规名称")
                for row in ws.iter_rows(min_row=2, values_only=True):
                    if not any(row):
                        continue
                    name = row[idx["储位名称"]]
                    if name:
                        bins_by_name[str(name).strip()] = (
                            row[qi] if qi is not None else None,
                            row[pi] if pi is not None else None,
                        )
            wb.close()
    except Exception as e:
        logger.warning(f"[确认保存] bins_data 兜底读取失败: {e}")

    fixed = 0
    for r in inventory_results:
        has_spec = bool(r.get("specName") or r.get("productName"))
        has_qty = r.get("systemQuantity") is not None
        if has_spec and has_qty:
            continue
        loc = str(r.get("binLocation", "")).strip()
        item = items_by_bin.get(loc) or {}
        bqty, bspec = bins_by_name.get(loc, (None, None))
        if not has_spec:
            spec = item.get("productName") or bspec
            if spec:
                r["specName"] = str(spec)
        if not has_qty:
            qty = item.get("systemQuantity")
            if qty is None:
                qty = bqty
            if qty is not None:
                r["systemQuantity"] = qty
        fixed += 1
    if fixed:
        logger.info(f"[确认保存] {task_no}: {fixed}/{len(inventory_results)} 行系统数据由服务端补齐 "
                    f"(inventoryItems={len(items_by_bin)}, bins_data={len(bins_by_name)})")
    return fixed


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
