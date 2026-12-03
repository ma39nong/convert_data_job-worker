"""TC-*：触觉标准消息结构校验（sensor_msgs/msg/Image、sensor_msgs/msg/PointCloud2）。"""
from __future__ import annotations

from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..scan import scan_episode


@check("TC-001", "触觉标准消息（Image / PointCloud2）载荷合法且与 devices.yaml 声明一致",
       spec_ref="触觉图像 / 分布力与阵列")
def tactile_arrays(ctx: RunContext) -> Outcome:
    scan = scan_episode(ctx)
    topics = sorted(scan.topic_kind("tactile_image") | scan.topic_kind("tactile_cloud"))
    if not topics:
        return passed("没有触觉 Image/PointCloud2 通道（不适用）")
    failures = {t: scan.decode_failures[t] for t in topics if t in scan.decode_failures}
    if scan.tactile_errors:
        return failed("存在结构非法的触觉标准消息", checked=scan.tactile_checked,
                      samples=scan.tactile_errors, decode_failures=failures)
    if failures:
        return indeterminate("部分触觉通道无法解码，未能检查", decode_failures=failures,
                             checked=scan.tactile_checked)
    return passed(f"检查 {scan.tactile_checked} 条触觉标准消息，结构合法", topics=topics)
