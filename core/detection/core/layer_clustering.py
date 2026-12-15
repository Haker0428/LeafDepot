"""分层聚类：根据box位置进行分层处理"""

import cv2
import numpy as np
from typing import Dict, List, Union
from pathlib import Path

from core.detection.utils.path_utils import get_output_path


def _adaptive_gap_threshold(avg_h: float, gap_ratio: float, total_box_count: int,
                            pile_name: str = "") -> float:
    """
    根据 YOLO 识别出的箱子总数和垛型自适应调整 gap 阈值。

    - 总箱子数 < 3（≤2箱）：阈值 2.0×平均箱高 —— 两个箱无论在哪两层都必然聚为同一层。
    - 4*7+2 且箱数 ≤ 5，或 3*10 且箱数 ≤ 4：阈值 0.85×平均箱高 ——
      箱数偏少（部分遮挡/顶层残缺）时同层箱中心距偏大，放宽判定避免误分层。
      (宽垛 5*5/5*6/5*8 少箱工况已不走阈值, 见 _group_centers_by_layer 的
      箱数约束聚类, 2026-11-25)
    - 其余情况：gap_ratio（默认 0.5×平均箱高）。
      (2026-11-18) 0.6→0.5: 后排更高一层的箱顶细条(可见高 0~1/3 正常箱高)与前排
      顶层箱的中心距被压到 0.4~0.6h，0.6 时细条并进顶层(如顶层误读4箱)。
      反向安全界: 真实相邻两层中心距 ≥ 0.5h+下层露出/2 > 0.5h(完全遮挡时检测不到
      箱)，同层中心差实测 ≤0.04h，故 0.5 不会误断同层、也不会误并真实两层。
    """
    if total_box_count < 3:
        return avg_h * 2.0
    if pile_name == "4*7+2" and total_box_count <= 5:
        # (2026-12-16) 0.85→0.90: 23-15-02工况前后排同层gap达0.88h被误劈
        return avg_h * 0.90
    if pile_name == "3*10" and total_box_count <= 4:
        return avg_h * 0.85
    if pile_name == "3*10":
        # (2026-12-07) >4箱时 0.5→0.75: 顶层远/近箱共存(前排宽+后排窄条)的y中心距
        # 可超0.5h被误劈, 0.8兜住同层混合(实测22-17-01等)
        return avg_h * 0.75
    return avg_h * gap_ratio
    return avg_h * gap_ratio


def _group_centers_by_layer(centers: list, avg_h: float, gap_ratio: float,
                            pile_name: str = "") -> list:
    """按 y 中心把 (yc, h, box) 序列分组为层。

    宽垛(5*5/5*6/5*8/5*2*3)走"箱数约束聚类"(2026-11-25, 2026-11-29扩展到全部箱数):
    每层可见最多2只箱 → 层数上限 = ceil(n/2), 即 少于3箱→1层, 少于5箱→2层,
    少于7箱→3层, 以此类推; 层界只在 gap≥0.8h 的间隙里取最大的若干刀(≤上限-1)。
      - 后排露头窄条与前排宽箱同层 gap 可达0.96h, 全局阈值要么并不掉要么误并
        真实层界(实测层界0.94~1.01h, 与同层0.96h 无分隔带)；
      - "只切最大间隙"保证窄条+前排聚为同层([1,1,2]→[2,2]);
      - "gap≥0.8h 才可切"保证单层3箱([3], 同层gap≤0.62h)不被强拆;
      - 奇数箱([1,2] vs [3])靠该门槛区分, 纯箱数映射区分不了。
    其余情况走原阈值聚类(含 ≤2箱 2.0、4*7+2/3*10 少箱 0.85、默认 gap_ratio)。
    """
    n = len(centers)
    if n < 3:
        return [list(centers)]
    if pile_name in ("5*5", "5*6", "5*8", "5*2*3"):
        gaps = [centers[i + 1][0] - centers[i][0] for i in range(n - 1)]
        max_cuts = max(0, (n + 1) // 2 - 1)   # n=3,4→1刀; 5,6→2刀; 7,8→3刀...
        # 门槛按箱数分档(实测): ≤4箱时同层间隙可达0.96h(后排窄条)需高门槛防误切;
        # ≥5箱时层内间隙≤0.05h而顶层层界可低至0.70h, 用0.5h门槛
        gate = (0.8 if n <= 4 else 0.5) * avg_h
        cand = sorted((g, i) for i, g in enumerate(gaps) if g >= gate)
        cuts = sorted(i for _, i in cand[-max_cuts:]) if max_cuts else []
        if not cuts:
            return [list(centers)]
        layers, prev = [], 0
        for i in cuts:
            layers.append(centers[prev:i + 1])
            prev = i + 1
        layers.append(centers[prev:])
        return layers
    # 默认: 原阈值聚类
    threshold = _adaptive_gap_threshold(avg_h, gap_ratio, n, pile_name)
    layers, current = [], [centers[0]]
    for i in range(1, n):
        if centers[i][0] - centers[i - 1][0] > threshold:
            layers.append(current)
            current = [centers[i]]
        else:
            current.append(centers[i])
    layers.append(current)
    return layers


def cluster_layers(boxes: List[Dict], pile_roi: Dict[str, float], gap_ratio: float = 0.5,
                  pile_name: str = "") -> Dict:
    """
    根据 box 的中心 y 坐标进行分层聚类（自动层数）
    """
    if not boxes:
        return {"layer_count": 0, "layers": []}

    centers = []
    for b in boxes:
        yc = 0.5 * (b["y1"] + b["y2"])
        h = abs(b["y2"] - b["y1"])
        centers.append((yc, h, b))
    centers.sort(key=lambda x: x[0])  # 从上到下排序

    avg_h = np.median([c[1] for c in centers])

    layers = _group_centers_by_layer(centers, avg_h, gap_ratio, pile_name)

    layer_info = []
    for idx, layer in enumerate(layers, start=1):
        boxes_in_layer = [c[2] for c in layer]
        avg_y = np.mean([c[0] for c in layer])
        layer_info.append({
            "index": idx,
            "avg_y": round(float(avg_y), 2),
            "boxes": boxes_in_layer
        })

    return {
        "layer_count": len(layer_info),
        "layers": layer_info
    }


def cluster_layers_with_roi(
    boxes: List[Dict],
    pile_roi: Dict[str, float],
    gap_ratio: float = 0.5,
    padding_ratio: float = 0.1,
    pile_name: str = ""
) -> Dict:
    """
    分层聚类 + 每层ROI提取
    """
    if not boxes:
        return {"layer_count": 0, "layers": []}

    centers = []
    for b in boxes:
        yc = 0.5 * (b["y1"] + b["y2"])
        h = abs(b["y2"] - b["y1"])
        centers.append((yc, h, b))
    centers.sort(key=lambda x: x[0])

    avg_h = np.median([c[1] for c in centers])

    layers = _group_centers_by_layer(centers, avg_h, gap_ratio, pile_name)

    layer_info = []
    for idx, layer in enumerate(layers, start=1):
        boxes_in_layer = [c[2] for c in layer]
        avg_y = np.mean([c[0] for c in layer])
        y_tops = [b["y1"] for b in boxes_in_layer]
        y_bottoms = [b["y2"] for b in boxes_in_layer]
        y_top = max(pile_roi["y1"], min(y_tops) - avg_h * padding_ratio)
        y_bottom = min(pile_roi["y2"], max(y_bottoms) + avg_h * padding_ratio)

        layer_info.append({
            "index": idx,
            "avg_y": round(float(avg_y), 2),
            "roi": {
                "y_top": round(float(y_top), 2),
                "y_bottom": round(float(y_bottom), 2)
            },
            "boxes": boxes_in_layer
        })

    return {
        "layer_count": len(layer_info),
        "layers": layer_info
    }


def cluster_layers_with_box_roi(
    boxes: List[Dict],
    pile_roi: Dict[str, float],
    gap_ratio: float = 0.5,
    padding_ratio: float = 0.1,
    pile_name: str = ""
) -> Dict:
    """
    分层聚类 + 每层ROI + 每个box的ROI信息
    """
    if not boxes:
        return {"layer_count": 0, "layers": []}

    centers = []
    for b in boxes:
        yc = 0.5 * (b["y1"] + b["y2"])
        h = abs(b["y2"] - b["y1"])
        centers.append((yc, h, b))
    centers.sort(key=lambda x: x[0])

    avg_h = np.median([c[1] for c in centers])

    # 聚类逻辑
    layers = _group_centers_by_layer(centers, avg_h, gap_ratio, pile_name)

    # 输出层结构
    layer_info = []
    for idx, layer in enumerate(layers, start=1):
        boxes_in_layer = []
        for j, c in enumerate(layer, start=1):
            b = c[2]
            x1, y1, x2, y2 = map(float, [b["x1"], b["y1"], b["x2"], b["y2"]])
            area = (x2 - x1) * (y2 - y1)
            boxes_in_layer.append({
                "id": j,
                "roi": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
                "conf": round(float(b["conf"]), 4),
                "area": round(area, 2)
            })

        avg_y = np.mean([c[0] for c in layer])
        y_tops = [b["y1"] for b in [c[2] for c in layer]]
        y_bottoms = [b["y2"] for b in [c[2] for c in layer]]
        y_top = max(pile_roi["y1"], min(y_tops) - avg_h * padding_ratio)
        y_bottom = min(pile_roi["y2"], max(y_bottoms) + avg_h * padding_ratio)

        layer_info.append({
            "index": idx,
            "avg_y": round(float(avg_y), 2),
            "roi": {
                "y_top": round(float(y_top), 2),
                "y_bottom": round(float(y_bottom), 2)
            },
            "boxes": boxes_in_layer
        })

    return {
        "layer_count": len(layer_info),
        "layers": layer_info
    }


def draw_layers_on_image(
    image_path: str,
    pile_roi: Dict[str, float],
    layer_result: Dict,
    save_path: str = "annotated_layers.jpg",
    show: bool = False,
    output_dir: Path = None
) -> str:
    """
    根据 layer_core 的结果在图像上绘制分层信息。
    """
    img = cv2.imread(image_path)
    if img is None:
        raise FileNotFoundError(f"未找到图像: {image_path}")

    layers = layer_result["layers"]
    # 绘制每个 box
    for l in layers:
        for b in l["boxes"]:
            x1, y1, x2, y2 = map(int, [b["x1"], b["y1"], b["x2"], b["y2"]])
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)

    # 绘制层中心线和文本
    for l in layers:
        y = int(l["avg_y"])
        cv2.line(img, (int(pile_roi["x1"]), y), (int(pile_roi["x2"]), y), (0, 255, 255), 2)
        text = f"Layer {l['index']} | {len(l['boxes'])} boxes"
        cv2.putText(img, text, (int(pile_roi["x1"]) + 10, y - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 255), 3)

    # 绘制 pile 外框
    cv2.rectangle(img,
                  (int(pile_roi["x1"]), int(pile_roi["y1"])),
                  (int(pile_roi["x2"]), int(pile_roi["y2"])),
                  (255, 0, 0), 3)

    if show:
        cv2.imshow("Layer Clustering", img)
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    else:
        output_path = get_output_path(save_path, output_dir)
        cv2.imwrite(output_path, img)
        print(f"✅ 分层可视化完成：{output_path}")
        return output_path
    return save_path


def draw_layers_with_roi(
    image_path: str,
    pile_roi: Dict[str, float],
    layer_result: Dict,
    save_path: str = "annotated_layers_roi.jpg",
    show: bool = False,
    output_dir: Path = None
) -> str:
    """
    可视化：绘制层中心线 + 层ROI矩形 + 层号文字
    """
    img = cv2.imread(image_path)
    if img is None:
        raise FileNotFoundError(f"未找到图像: {image_path}")

    layers = layer_result["layers"]

    # 绘制 pile 框（蓝色）
    cv2.rectangle(img,
                  (int(pile_roi["x1"]), int(pile_roi["y1"])),
                  (int(pile_roi["x2"]), int(pile_roi["y2"])),
                  (255, 0, 0), 3)

    for l in layers:
        y_top = int(l["roi"]["y_top"])
        y_bottom = int(l["roi"]["y_bottom"])
        color = (0, 255, 255)  # 黄色线

        # 层矩形ROI
        cv2.rectangle(img,
                      (int(pile_roi["x1"]), y_top),
                      (int(pile_roi["x2"]), y_bottom),
                      (0, 255, 255), 2)

        # 层中心线
        y_mid = int(l["avg_y"])
        cv2.line(img, (int(pile_roi["x1"]), y_mid), (int(pile_roi["x2"]), y_mid), color, 2)

        # 标注层号 + 数量
        text = f"L{l['index']} | {len(l['boxes'])} boxes"
        cv2.putText(img, text, (int(pile_roi["x1"] + 20), y_mid - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 255), 3)

        # 绘制 box
        for b in l["boxes"]:
            x1, y1, x2, y2 = map(int, [b["x1"], b["y1"], b["x2"], b["y2"]])
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)

    if show:
        cv2.imshow("Layer ROI Visualization", img)
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    else:
        output_path = get_output_path(save_path, output_dir)
        cv2.imwrite(output_path, img)
        print(f"✅ 层ROI可视化完成：{output_path}")
        return output_path
    return save_path


def draw_layers_with_box_roi(
    img_path: str,
    pile_roi: Dict[str, float],
    layer_result: Dict,
    save_path: str = "annotated_layers_green.jpg",
    show: bool = False,
    target_layers: Union[int, List[int], None] = None,
    alpha: float = 0.3,          # 透明度
    layer_color=(0, 255, 0),    # 层ROI绿色
    box_color=(0, 200, 255),    # box框青橙色
    box_thickness: int = 5,     # 边框粗度
    output_dir: Path = None
):
    """
    分层+Box可视化：
    层ROI使用绿色半透明背景，Box使用粗边框
    """
    img = cv2.imread(img_path)
    if img is None:
        raise FileNotFoundError(f"未找到图像: {img_path}")

    overlay = img.copy()  # 用于绘制半透明层

    # 统一 target_layers 格式
    if isinstance(target_layers, int):
        target_layers = [target_layers]
    if target_layers is not None:
        target_layers = set(target_layers)

    # 🟦 绘制 pile 外框（蓝色）
    cv2.rectangle(
        img,
        (int(pile_roi["x1"]), int(pile_roi["y1"])),
        (int(pile_roi["x2"]), int(pile_roi["y2"])),
        (255, 0, 0),
        4,
    )

    # 🟩 绘制每一层 ROI 和 box
    for layer in layer_result["layers"]:
        idx = layer["index"]
        if target_layers and idx not in target_layers:
            continue

        y_top = int(layer["roi"]["y_top"])
        y_bottom = int(layer["roi"]["y_bottom"])
        y_mid = int(layer["avg_y"])

        # 层ROI绿色半透明背景
        cv2.rectangle(
            overlay,
            (int(pile_roi["x1"]), y_top),
            (int(pile_roi["x2"]), y_bottom),
            layer_color,
            -1,  # 填充模式
        )

        # 层中心线
        cv2.line(
            img,
            (int(pile_roi["x1"]), y_mid),
            (int(pile_roi["x2"]), y_mid),
            (0, 255, 255),
            2,
        )

        # 层文本
        text = f"L{idx} | {len(layer['boxes'])} boxes"
        cv2.putText(
            img,
            text,
            (int(pile_roi["x1"]) + 15, y_mid - 15),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.2,
            (0, 255, 0),
            3,
        )

        # 绘每个 box 边框
        for b in layer["boxes"]:
            x1, y1, x2, y2 = map(
                int, [b["roi"]["x1"], b["roi"]["y1"], b["roi"]["x2"], b["roi"]["y2"]]
            )
            cv2.rectangle(img, (x1, y1), (x2, y2), box_color, box_thickness)
            cv2.putText(
                img,
                f"B{b['id']}",
                (x1 + 5, y1 + 25),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                box_color,
                2,
            )

    # ⚙️ 将 overlay 与原图融合
    img = cv2.addWeighted(overlay, alpha, img, 1 - alpha, 0)

    # 保存 / 显示
    if show:
        cv2.imshow("Layer + Box ROI", img)
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    else:
        output_path = get_output_path(save_path, output_dir)
        cv2.imwrite(output_path, img)
        print(f"✅ 可视化完成：{output_path}")
        return output_path
    return save_path


def visualize_layers(
    image_path: str,
    boxes: list,
    pile_roi: dict,
    save_path: str = "annotated_layers.jpg",
    gap_ratio: float = 0.5,
    show: bool = False,
    output_dir: Path = None
):
    """
    一站式调用：分层聚类 + 可视化绘制
    """
    layer_result = cluster_layers(boxes, pile_roi, gap_ratio=gap_ratio)
    annotated_path = draw_layers_on_image(
        image_path=image_path,
        pile_roi=pile_roi,
        layer_result=layer_result,
        save_path=save_path,
        show=show,
        output_dir=output_dir
    )
    layer_result["annotated_path"] = annotated_path
    return layer_result


def visualize_layers_with_roi(
    image_path: str,
    boxes: list,
    pile_roi: dict,
    save_path: str = "annotated_layers_roi.jpg",
    gap_ratio: float = 0.5,
    padding_ratio: float = 0.1,
    show: bool = False,
    output_dir: Path = None
):
    """
    一站式接口：分层聚类 + 层ROI计算 + 可视化
    """
    layer_result = cluster_layers_with_roi(boxes, pile_roi, gap_ratio, padding_ratio)
    annotated_path = draw_layers_with_roi(
        image_path=image_path,
        pile_roi=pile_roi,
        layer_result=layer_result,
        save_path=save_path,
        show=show,
        output_dir=output_dir
    )
    layer_result["annotated_path"] = annotated_path
    return layer_result


def visualize_layers_with_box_roi(
    image_path: str,
    boxes: list,
    pile_roi: dict,
    save_path: str = "annotated_layers_boxes.jpg",
    gap_ratio: float = 0.5,
    padding_ratio: float = 0.1,
    show: bool = False,
    target_layers: Union[int, List[int], None] = None,   # 👈 新增参数
    alpha=0.35,              # 阴影透明度
    layer_color=(0, 255, 0), # 绿色层背景
    box_color=(0, 0, 255), # 明亮橙色box框
    box_thickness=7,        # 边框更粗
    output_dir: Path = None
):
    """
    一站式接口：分层 + 层ROI + Box ROI 可视化
    """
    result = cluster_layers_with_box_roi(boxes, pile_roi, gap_ratio, padding_ratio)
    annotated_path = draw_layers_with_box_roi(
        img_path=image_path,
        pile_roi=pile_roi,
        layer_result=result,
        save_path=save_path,
        show=show,
        target_layers=target_layers,
        alpha=alpha,
        layer_color=layer_color,
        box_color=box_color,
        box_thickness=box_thickness,
        output_dir=output_dir
    )
    result["annotated_path"] = annotated_path
    return result

