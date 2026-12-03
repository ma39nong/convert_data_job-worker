# 检查项清单

基于最新《数据格式要求》瘦身对齐：采用**零自定义 ROS 消息**（全标准 ROS 2 消息 + `foxglove_msgs/msg/CompressedVideo`）、三级共享目录（兼容自包含交付）、单文件 `data.mcap`（超长录可选分片）、MCAP 原生双时间（移除 `SampleTiming` 与 `sample_index.parquet`）及 `events.jsonl` / `clock_mapping.yaml`。

## 判定原则

- 规范明确要求的客观事实（MCAP 容器、H.264 码流、RVL 负载、清单哈希、字段约束）→ 不满足判 `fail`。
- 依赖认证目标配置（事件词表、场景门限）或缺失输入证据 → 未配置时判 `indeterminate`，代码中不内置隐式门限。
- 检查器抛异常 → `indeterminate`（`reason=checker_error`），属于检查器 bug。

## 检查项（共 30 项，含 1 项可选建议检查 DP-002 与 3 项可选场景检查 SC-S2/S3/S4）

| 检查项 | 检查内容 | 适用场景 | 级别 | 状态 |
| --- | --- | --- | --- | --- |
| ID-001 | 目标与 `episode.json` 双方录制器 `name/version/commit` 有效且一致 | 全部 | 阻断 | 已实现 |
| ID-002 | 认证目标登记的配置文件在 episode 或 `_shared/` 中存在且 SHA-256 一致 | 全部 | 阻断 | 已实现 |
| ST-001 | 本目录必需文件（`metadata.yaml`、`episode.json`、`manifest.json`、`channel_stats.json`、`checksums.sha256`、`data.mcap`/`data_*.mcap`）及共享/本地资产齐全；启用关节状态或声明模型时模型目录非空 | 全部 | 阻断 | 已实现 |
| ST-002 | `episode.json` 必填字段、`task_result`、`recorder` 及三级布局下的 `assets` 引用完整 | 全部 | 阻断 | 已实现 |
| ST-003 | `manifest.status` 符合场景预期（S3 为 `interrupted`，其余为 `complete`） | 全部 | 阻断 | 已实现 |
| ST-004 | `manifest.json` 覆盖全部本目录载荷（排除自身与 `checksums.sha256`），大小与 SHA-256 一致 | 全部 | 阻断 | 已实现 |
| ST-005 | `checksums.sha256` 覆盖 `manifest.json` 与全部本目录载荷、排除自身且哈希一致 | 全部 | 阻断 | 已实现 |
| ST-006 | 配置、标定、`assets.*_ref`（含 SHA-256）及模型（URDF/SDF/MuJoCo/等价描述）依赖在允许资产根内可解析，禁止绝对路径或 `package://` | 全部 | 阻断 | 已实现 |
| MC-001 | `profile=ros2`、消息编码 `cdr`、每 channel 内嵌完整传递依赖 schema，且不含已废弃自定义包（无需目录 `schemas/`） | 全部 | 阻断 | 已实现 |
| MC-002 | 全部 Chunk 为 `zstd`、无 Chunk 外消息；chunk/message index、statistics 齐全；Chunk CRC 与 Summary CRC 启用且校验一致 | 全部 | 阻断 | 已实现 |
| MC-003 | rosbag2 外层压缩关闭、`storage_identifier=mcap`、实际 MCAP 相对路径、总消息数与逐 topic 计数一致 | 全部 | 阻断 | 已实现 |
| MD-001 | 启用通道在 MCAP 中有消息；S1 不允许缺失，其他场景须有 `unavailable` 事件 | 全部 | 阻断 | 已实现 |
| MD-002 | RGB 通道声明角色，CRF 符合角色策略（主 18 / 腕 16）；退让档 CRF 20 须有完整批准记录 | 全部 | 阻断 | 已实现 |
| TM-001 | 各业务通道采集时间（`header.stamp` / `CompressedVideo.timestamp`）与 MCAP `publish_time` 一致且严格递增（TF 除外；回退须有 `clock` 事件） | 全部 | 阻断 | 已实现 |
| TM-002 | MCAP `log_time`（接收时间）为正且文件内单调，`episode.json` `start_time_ns <= end_time_ns` | 全部 | 阻断 | 已实现 |
| TM-003 | `configs/clock_mapping.yaml` 有效，可选 `/recording/clock_mapping` 与 `events.jsonl` / `/recording/events` 的 JSON 载荷合法且同一时钟 `valid_from_ns` 不倒退 | 全部 | 阻断 | 已实现 |
| VD-001 | RGB（`foxglove_msgs/msg/CompressedVideo`）每条消息 `format="h264"` 且 `data` 为 Annex-B | 全部 | 阻断 | 已实现 |
| VD-002 | 每个 IDR 首个 VCL 前有适用 SPS/PPS，参数集 ID 引用一致，非 IDR 处不改变参数集 | 全部 | 阻断 | 已实现 |
| VD-003 | 不存在 B slice | 全部 | 阻断 | 已实现 |
| VD-004 | 关键帧全为 IDR、首帧/分片首帧/重连首帧为 IDR、GOP ≤ 策略上限；若存在可选 `keyframes.json` 则交叉核对 | 全部 | 阻断 | 已实现 |
| VD-005 | 客观码流属性：8-bit `yuv420p`、SPS 原生宽高 == `devices.yaml`、保留 x264 SEI、`keyint/scenecut/bframes/open_gop/rc/crf/psy_rd` 合规（不强制绑定 FFmpeg 发行版后缀或 x264 算法指纹） | 全部 | 阻断 | 已实现 |
| VD-006 | SPS/VUI 色彩四项存在、禁止 `unspecified`，且与 `devices.yaml` 一致 | 全部 | 阻断 | 已实现 |
| VD-007 | 按 topic 核对 `channel_stats.json` 消息数、非负错误计数（null 须有原因）及 `ffprobe` 完整可解码帧数 | 全部 | 阻断 | 已实现 |
| DP-001 | `16UC1; compressedDepth rvl` 含 ConfigHeader 与宽高、可完整解码且尺寸与 `/depth/camera_info` 一致 | 全部 | 阻断 | 已实现 |
| DP-002 | 可选旁路深度抽检（仅在 `runs.yaml` 显式提供 `reference.depth_raw_dir` 时比对；默认由编解码库离线单测保证，不阻断认证） | S1 | 建议 | 已实现 |
| DP-003 | 浮点深度保持 `32FC1`、step/长度/字节序一致、未被静默量化为 `16UC1` | 全部 | 阻断 | 已实现 |
| TC-001 | 触觉标准消息（`sensor_msgs/msg/Image` / `PointCloud2`）载荷尺寸、编码与 `devices.yaml` 通道级静态声明一致 | 全部 | 阻断 | 已实现 |
| SC-S2-001 | （可选场景）每片含 schema/channel、各路 RGB 首帧为带 SPS/PPS 的 IDR、跨片 `publish_time` 严格递增 | S2（可选） | 阻断 | 已实现 |
| SC-S3-001 | （可选场景）中断后无 `status=complete` 残留、已写 Chunk CRC 完整且仅允许尾部截断、有 `interrupted` 与 `recovery` 事件及 `episode.json.recovery` 记录 | S3（可选） | 阻断 | 已实现 |
| SC-S4-001 | （可选场景）断连区间有成对 `unavailable`（同 `event_id` 的 `start/end`）、其他通道速率达标、断连通道重连恢复且 RGB 首帧为带 SPS/PPS 的 IDR | S4（可选） | 阻断 | 已实现 |

## 主要格式假设

- **A1 `manifest.json`**：`{"status": "complete|interrupted", "files": [{"path": "...", "size": 123, "sha256": "..."}]}`
- **A2 `episode.json`**：含 13 个基础字段 + `recorder: {name, version, commit}` + 三级共享布局下的 `assets: {model_ref, calibration_ref, devices_ref, config_ref}`（及 S3 恢复后的 `recovery: {tool, version, recovered_at_ns}`）
- **A3 `devices.yaml`**：位于 `../_shared/devices.yaml`（或自包含包内），结构 `devices: [{device_id, channels: [{topic, type, recording, role, crf, width, height, color, ...}]}]`
- **A8 `keyframes.json`（可选）**：单 MCAP 场景可省略；存在时按 `{"keyframes": [{topic, frame_index, log_time_ns, mcap_path, reason}]}` 交叉核对
- **A9 `channel_stats.json`**：`{"streams": [{topic, message_count, dropped_frames, encode_errors, decode_errors, actual_rate_hz, null_reasons: {...}}]}`（也接受 `"channels"` 键或顶层列表）
- **A10 `event_types`**：事件 `event_type` 词表（来自 `events.jsonl` 或 `/recording/events` `std_msgs/msg/String` JSON）由 `certification_target.yaml` 的 `event_types` 声明
