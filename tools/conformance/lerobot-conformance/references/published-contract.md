<title>数据格式要求</title>

<callout emoji="📌">
**适用范围与核心原则**：面向几分钟级常规具身采集（本地存储）与离线 LeRobot v2.1（`schema_version=2`）训练包发布。归档层采用**零自定义 ROS 消息**的单文件 ROS 2 MCAP（全标准 ROS 2 消息 + Foxglove 原生 H.264 视频）；机型模型与批次标定/配置按级共享引用、不逐条拷贝；发布层保留原生采样序列、≤640 px 直接 remux 零二次编码、按 `source_episode_uid` 防划分泄漏。存量 legacy 包迁移与下游训练加载器改造另行排期。
</callout>

# 采集通道和 MCAP 消息

设备 topic 共用前缀 `/devices/<device_id>/`，下表给出后缀。`device_id` 与 `sensor_id` 使用稳定标识，左右侧、手指、相机角色在批次 `devices.yaml` 中映射。所有配置文件中的消息类型均须填写完整 ROS 2 类型名 `pkg/msg/Type`。设备提供且启用的原生通道全部录入，图像和数组使用二进制载荷。

| **采集数据** | **Topic 后缀及 ROS 消息（全名）** | **写入内容与约束** |
|-|-|-|
| 相机 RGB | `cameras/<sensor_id>/color/image_h264`  <br/>`foxglove_msgs/msg/CompressedVideo` | `timestamp`（统一采集时间）、`frame_id`（相机光学系）、`format="h264"`、`data`。每条消息承载一张图像对应的完整 Annex-B H.264 access unit；Foxglove / Lichtblick 拖入即播。 |
| 毫米整数深度 | `cameras/<sensor_id>/depth/image_raw/compressedDepth`  <br/>`sensor_msgs/msg/CompressedImage` | `format` 精确填写 `16UC1; compressedDepth rvl`。`data` 按固定版本 `compressed_depth_image_transport` 写 ConfigHeader、宽高、RVL 数据，无损解码为原 uint16（1 count = 1 mm，光学 Z 深度 0 表示无效）。原始与对齐深度使用不同 `<sensor_id>`，各自配对 `/depth/camera_info`。 |
| 米制浮点深度 | `cameras/<sensor_id>/depth/image_raw`  <br/>`sensor_msgs/msg/Image` | `encoding="32FC1"`，单位 m。保留 float32 位模式及 NaN、±Inf 原义，禁止静默量化为 16UC1，使用 MCAP Chunk Zstd 无损压缩。 |
| 触觉图像 | `tactile/<sensor_id>/image/<signal_id>`  <br/>`sensor_msgs/msg/Image` | 原图、形变图等各用独立 `signal_id`，保留原始宽高、位深、通道顺序和每个像素，使用无损 Zstd。 |
| 触觉 F6 | `tactile/<sensor_id>/wrench`  <br/>`geometry_msgs/msg/WrenchStamped` | 按 Fx/Fy/Fz/Tx/Ty/Tz 解释（N、N·m）；表达坐标系、力矩原点和设备原 dtype 在 `devices.yaml` 声明。若从原始计数换算，原始计数另存。 |
| 分布力与阵列 | `tactile/<sensor_id>/field/<signal_id>`  <br/>`tactile/<sensor_id>/array/<signal_id>`  <br/>`sensor_msgs/msg/Image` 或 `PointCloud2` | 保存 DIST_FORCE、压力、位移等全部启用触觉阵列输出。2D 规则阵列优先用标准 `sensor_msgs/msg/Image`（如 `32FC1`/`32FC3`/`16UC1`，Foxglove 可直接查看热力图），稀疏 3D 点阵用 `PointCloud2`；轴名、分量名、单位和网格标定在 `devices.yaml` 通道级声明一次。 |
| 关节与末端状态 | `state/joints` → `sensor_msgs/msg/JointState`  <br/>`state/end_effectors/<id>/{pose,twist,wrench}` → `geometry_msgs/msg/{PoseStamped,TwistStamped,WrenchStamped}` | 关节存 `name/position/velocity/effort`（非空数组与 `name` 等长，缺项留空并在清单声明；旋转 rad，直线 m）。末端存位置、四元数 `x/y/z/w`、速度、力/力矩及坐标系。 |
| 其他设备状态 | `state/gripper/<signal_id>` → `sensor_msgs/msg/JointState`  <br/>`state/odometry` → `nav_msgs/msg/Odometry`  <br/>`sensors/<id>/imu` → `sensor_msgs/msg/Imu`  <br/>`state/diagnostics` → `diagnostic_msgs/msg/DiagnosticArray` | 按设备能力存夹爪开口/力/接触、底盘位姿速度、IMU 与运行状态/故障码。各通道在 `devices.yaml` 声明 `value_origin`（`measured/estimated/derived`）。 |
| 动作来源与下发 | `action/source`（遥操/策略输入）  <br/>`action/command`（实际下发指令）  <br/>标准 `JointState` / `PoseStamped` / `TwistStamped` | 高频控制流仅存紧凑数值与时间戳，不逐帧拼接 `action_id` 字符串。控制模式、控制器 ID、目标顺序、单位、`absolute/delta` 及参考系在 `devices.yaml` 声明；模式切换时在 `events.jsonl`（或 `/recording/events` JSON）记一条事件。若底层控制器确有故障/拒单反馈，可按需记录可选通道 `action/feedback`（`DiagnosticArray` 或事件）。 |
| 相机标定与坐标 | `cameras/<sensor_id>/{color,depth}/camera_info` → `sensor_msgs/msg/CameraInfo`  <br/>`/tf`、`/tf_static` → `tf2_msgs/msg/TFMessage` | 保存宽高、畸变模型、D/K/R/P、ROI、binning 与光学系。每条 episode 带完整 `/tf_static` 快照及动态 `/tf`。全局 SI、右手系，相机光学系为 x 右、y 下、z 前。 |

**RGB 母版编码要求（硬底线）**：使用 `libx264 / medium`、8-bit `yuv420p`，`psy-rd` 保持默认（不额外 `tune` 或覆盖），**禁止剥离 x264 SEI**。主相机 CRF 18、腕部 CRF 16，辅助相机（`aux_*`）默认 CRF 18（允许按需用 CRF 16，与 `devices.yaml` 一致即可，免额外审批）；CRF 20 仅限已记录 `approved_by, approval_ref, reason, scope` 的空间退让档。固定闭合 GOP 30 帧、无 B 帧，每个 IDR 首个 VCL 前必带适用 SPS/PPS：

```bash
-c:v libx264 -preset medium -crf 18 -pix_fmt yuv420p -g 30 -keyint_min 30 -sc_threshold 0 -bf 0 -x264-params open-gop=0:repeat-headers=1:annexb=1
```

**色彩与校验口径**：归档编码前即须确定各相机的 `range, matrix, primaries, transfer` 及来源，并同步写入 `devices.yaml` 和 H.264 SPS/VUI，**禁止 `unspecified`**；同时在 `devices.yaml` 记录原生整数宽高 `width/height`、输入 `encoding/upstream_codec`、帧率及可用曝光/增益。验收只校验码流客观属性（codec、8-bit 4:2:0、原生宽高、CRF/GOP/闭合/无 B 帧、VUI 色彩），**不锁死操作系统 FFmpeg 发行版构建后缀或 x264 内部算法指纹**。深度 RVL 无损性由编解码库离线单元测试保证，现场采集不要求双写未压缩 `.npy`。

# 三级归档目录、时间与容器规则

针对本地盘阵或共享存储下的几分钟常规采集，采用**机型级模型 + 批次级标定/配置 + 轻量单条 episode** 三级目录，避免逐条拷贝 URDF/mesh、标定和 schema 产生海量重复小文件。默认单条 episode 为单个 `data.mcap`，仅在超长录制（> 2 GB）时启用分片扩展。

```plaintext
assets/models/<robot_model>_<model_version>/       # 机型级共享：URDF/等价模型、关节映射及全部 mesh 依赖

<task_family>/<date>/<session_id>/
  _shared/                                         # 批次/session 级共享（标定或配置不变时共用）
    devices.yaml                                   # 设备/传感器、角色、原生宽高/频率、CRF/色彩、通道能力与动作空间
    calibration/                                   # 相机内外参、触觉零点/灵敏度、网格几何、版本与生效区间
    configs/                                       # 驱动、时钟映射（clock_mapping.yaml）、编码器与 MCAP 参数
  <episode_id>/                                    # 单条 episode（默认单 MCAP，对外独立交付时再按需物化共享资产）
    data.mcap                                      # 单文件归档（内嵌完整 ROS 2 Schema；仅超长录启用 data_00000.mcap 等分片）
    metadata.yaml                                  # storage_identifier=mcap、topic、消息计数、rosbag2 版本
    episode.json                                   # 身份、任务、时间、结束原因、recorder 与共享资产引用+SHA-256
    channel_stats.json                             # 按 topic 的消息数、首末时间、实测频率、丢帧/错误及 null_reasons
    events.jsonl                                   # 可选：模式切换/断连/时钟跳变/中断恢复等区间级事件（无事件可省略）
    manifest.json                                  # 规范版本、写盘状态、本目录载荷的相对路径/字节数/SHA-256
    checksums.sha256                               # 覆盖本目录 manifest 及其全部载荷，排除自身
```

**episode.json 必填字段**：`schema_version`、`episode_id`、`episode_uid`（全局唯一）、`session_id`、`recording_id`、`task_id`、`task_description`、`task_result`（`success/failure/unknown`）、`source_type`、`source_id`、`start_time_ns`、`end_time_ns`、`end_reason`、`recorder`（`{name, version, commit}`），以及共享资产引用 `assets`（`model_ref`、`calibration_ref`、`devices_ref`、`config_ref`，均带相对路径与 SHA-256）。若启用可选的异常中断恢复流程，经恢复工具处理后另写 `recovery: {tool, version, recovered_at_ns}`。

**时间同步与异常事件（无 1:1 SampleTiming / 无 sample_index.parquet）**：采集主机与设备优先通过 PTP/NTP 对时。业务消息的 `header.stamp`（`CompressedVideo` 为 `timestamp`）统一存采集时间（UTC Unix ns，单调递增；TF 保留各子变换原时间）；MCAP 原生 `log_time` 存主机接收时间，`publish_time` 存统一采集时间。时钟映射统一在 `_shared/configs/clock_mapping.yaml` 声明（运行期若有锚点变更，可按需向 `/recording/clock_mapping` 发布标准 `std_msgs/msg/String` JSON）。设备断连、大段丢帧、时钟跳变、模式切换、中断恢复等**区间级**事件写入可选的 `events.jsonl`（或 MCAP `/recording/events` `std_msgs/msg/String` JSON），持续异常用同 `event_id` 成对记录 `phase=start/end`，不要求每丢 1 帧发 1 条事件。

**MCAP 容器与异常收尾**：使用 ROS 2 profile、CDR、Chunk Zstd，保留 message/chunk index 与 statistics，**强制开启 Chunk CRC 与 Summary CRC**，关闭 rosbag2 外层二次压缩。常规几分钟短录推荐 **Fail-Fast（快速失败）**：先写暂存目录，正常收尾并核验通过后原子移入正式目录再写 `manifest.status=complete`；遇到进程异常中断或设备断连直接中止作废，**严禁生成虚假 `complete`**。若面向超长录/高可用场景启用可选的跨分片、中断抢救或断连续录能力，再对应满足：分片首帧带 SPS/PPS 的 IDR；异常中断仅允许尾部截断、已写 Chunk CRC 完整且恢复后标记 `status=interrupted`；单设备断连隔离故障通道、重连首帧为带 SPS/PPS 的 IDR。录制器上线认证**默认仅必测正常录制（S1）**；跨分片（S2）、异常中断恢复（S3）、断连续录（S4）保留为可选检验场景，按需启用。

# MCAP 转成哪些训练字段

从批次 `devices.yaml` 的稳定设备 ID 和物理角色生成 LeRobot 特征键。转换保留源帧数、顺序、采集时间和完整视野，640 像素长边上限仅适用于发布包 RGB 视频。

| **MCAP 来源** | **LeRobot 字段或载荷** | **转换要求** |
|-|-|-|
| RGB 长边 ≤ 640 px | `observation.images.<role>`  <br/>MP4 / H.264 | `mode=remux`，`reencoded=false`，直接 stream copy，原宽高不变、小图不放大（如 640×400 → 640×400）。须加 `-movflags +write_colr` 写 `colr(nclx)`，`stts` 时长 > 0、`ctts` 偏移 = 0；核对 VCL/SPS/PPS 与母版一致及相对 PTS 误差 ≤ 1 tick。 |
| RGB 长边 > 640 px | 同一相机语义键  <br/>MP4 / H.264 | `mode=resize_transcode`，`reencoded=true`。等比缩至长边 640，短边就近取正偶数，等距取 4 的倍数（如 848×530 → 640×400，1080×1920 → 360×640）。使用标准 FFmpeg 滤镜（如 `bicubic/lanczos/bilinear`）与原相机角色 x264 配置，全幅不裁剪不补边。核对目标尺寸、帧数、时间单调、色彩标签和无损坏帧（不要求单线程逐比特重放一致）。 |
| 整数 / 浮点深度 | `observation.depths.<camera_semantic_key>`  <br/>原生数组或无损载荷 | 按发布配置导出。整数 RVL 可保留或转 16-bit 无损 PNG（逐帧回读与 RVL 解码像素一致），声明 `unit/invalid_policy/shape/dtype`；32FC1 保持 float32 原位模式。 |
| 触觉图、F6、力场和阵列 | `observation.tactile.<side>.<finger>.deformation`  <br/>同前缀 `.wrench` 或扩展键 | 按启用模态导出形变图、六维力及版本化扩展键，保留原生网格、dtype、单位和坐标系。`.wrench` 须声明 `shape=[6]`、6 个分量名、单位与参考系。 |
| 机器人状态 | `observation.state`  <br/>`nullable float32[n]` | 按 `state_spec` 顺序构建。仅当直接取自 `time.reference_stream` 时设 `assembly=native_joint_sample` 并直接填向量；来自独立异步通道时设 `assembly=load_time`，训练表该列须填 `null`，原生样本全量存入 `streams/`。 |
| 动作来源 / 下发 | `action`  <br/>`nullable float32[m]` | 在 `numeric_sources` 明确选用的动作环节（`source/command`）与 topic。用 `action_spec` 与 `action_space` 声明维序、控制目标、`absolute/delta` 及参考系。独立异步流同样设 `assembly=load_time` 且参考行填 `null`；若训练期转 delta，仅在加载期执行一次。 |
| 任务及可选标注 | `task_index` → `meta/tasks.jsonl`  <br/>`stage.coarse_index / fine_index` → `meta/stages.jsonl` | 任务索引对应英文 prompt；阶段单列并保存 `kind/index/vocab_id/text`，禁止将阶段混入 `task_index`（`task_index_carries_stage=false`）。臂参与标记使用 `observation.arm_engaged`。 |

**相机角色与视频策略**：语义角色取 `head`、`wrist_left`、`wrist_right`、`interaction` 或协议声明的 `aux_<name>`。按“母 episode × 相机 × 媒体段”写 MP4，PTS 按统一采集时间差计算、严格递增、无 B 帧时 `DTS=PTS`，SPS/VUI 与 MP4 `colr(nclx)` 均写归档四项色彩值。包级在 `platform_protocol.video.<feature_key>.publication` 声明 `max_long_edge=640, allow_upscale=false`；逐段在 `platform_index.sources[].publication` 记录 `mode, reencoded, source_size, output_size`（均按 `[宽,高]`）及 `resize_filter`（remux 填 `null`）。跨解码库（FFmpeg 与 PyAV）独立 RGB 复核允许 ≤ 2 的定点舍入码值误差。

# LeRobot 目录、训练行和来源索引

发布包目录保持精简低小文件：转换器的构建日志、环境快照与 CI 校验报告留在任务日志或平台记录中，**不塞入训练数据集目录**。

```plaintext
<dataset_name>/
  data/chunk-*/episode_<episode_index>.parquet
  videos/chunk-*/<feature_key>/episode_<source_video_index>_part_<media_segment_index>.mp4
  indices/source/<source_episode_uid>/<camera_id>/part_<media_segment_index>/frames.parquet
  indices/episodes/episode_<episode_index>/<camera_id>/row_to_frame.npy
  streams/<source_episode_uid>/<stream_id>.parquet
  meta/info.json                  # codebase_version=v2.1、fps、features、shape/names、路径模板
  meta/episodes.jsonl             # 每个物理训练子段一行：episode_index、tasks、length
  meta/tasks.jsonl                # 英文任务词表（启用阶段时另写 stages.jsonl）
  meta/episodes_stats.jsonl       # 按有效子段 [start,end) 内原生样本计算的统计量（含异步流和视频帧数）
  meta/platform_protocol.json     # schema_version=2：字段语义、相机映射、采样与来源规则
  meta/platform_index.json        # sources、training_episodes、numeric_streams 的路径/计数/偏差/哈希
  meta/platform_segments.jsonl    # segment 与 gap/excluded，记录母子关系与 [start,end) 区间
  meta/platform_manifest.json     # 有效文件 size/SHA-256、counts、generator_commit、dataset_fingerprint
  _SUCCESS                        # 核对通过并在同挂载点 fsync + 原子 rename 后写入完成标记
```

**训练 Parquet 八个必需列**：`observation.state: nullable float32[n]`、`action: nullable float32[m]`、`timestamp: float32`（秒）、`source_timestamp_ns: int64`（统一采集时间）、`frame_index / episode_index / index / task_index: int64`。`time.reference_stream` 的一条原生消息对应一行；`frame_index` 为子段内从 0 连续的行号，`index` 为包内全局行号；`timestamp = float32((source_timestamp_ns - origin_ns) / 1e9)`。`episodes_stats.jsonl` 始终按子段 `[start, end)` 内各特征的**原生样本**计算 `count/min/max/mean/std`（总体标准差 `ddof=0`），异步 `load_time` 特征（如训练表全 `null` 的 100 Hz `action`）与双臂/双手多流分块特征（`numeric_sources` 为列表）均按各原生流逐块统计对应维度切片，视频特征统计该区间内原生帧数。

**streams 表**保存启用数值/无损模态的原生样本，精简为 `sample_index: uint64`、`capture_timestamp_ns: int64`、`receive_timestamp_ns: int64`、`payload: binary`（原始 CDR 或 16-bit PNG）；对应 `topic`、`schema_name`、`schema_sha256`、`payload_encoding`（及深度 `unit/invalid_policy/shape/dtype`）统一登记在 `platform_index.json` 的 `numeric_streams[]`。

**platform_protocol.json** 必填 `schema_version=2`、`protocol_id`（须以 `/v<正整数>` 结尾）、`embodiment`、`hardware`（`robot_model/calibration_version`，`firmware` 可选，与 MCAP 采集字段对齐）、`cameras`、`cameras_hardware`、`cameras_unused`、`state_spec/action_spec`（每维 `index/name/class/unit/frame/reference/block` 与 `info.json` 对齐）、`joint_blocks`、`numeric_sources`、`action_space`、`time`、`frame_indexing`、`load_sampling`（含 `plan_version/plan_id`、`runtime_video_scan=false`、`cross_segment_horizon=false`）、`video`、`preprocessing`（`stored_crop=false`、`stored_decimation=false`、`stored_resize` 与实际一致）、`statistics`（`scope="native_samples_in_training_segment"`）、`stage`、`lineage`（含 `generator.{name,version,commit}`）、`integrity`（`validation_profile="native_indexed_v2"`、`manifest="meta/platform_manifest.json"`）、`quality_tier/quality_status` 与 `config_compliance`。

**帧表与行映射结构**：母 episode × 相机 × 媒体段对应一份 MP4 和一张 `frames.parquet`（静态相机/时钟属性留在 `platform_index.sources[]`，不再逐帧重复）；训练子段 × 发布相机对应一个定长 `row_to_frame.npy`，支持按子段局部行号 O(1) 寻址：

```plaintext
frames.parquet  （一行 = 该 MP4 的一帧）
  frame_index:uint64, pts:int64, capture_timestamp_ns:int64
  is_keyframe:bool, preceding_keyframe_index:uint64

row_to_frame.npy  （一项 = 子段一行，小端结构化 dtype，NPY 表头与 platform_index 登记一致）
  row_index:<i8, source_frame_index:<u8, source_pts:<i8, preceding_keyframe_pts:<i8
  capture_timestamp_ns:<i8, delta_ns:<i8, sampling_period_ns:<u8
```

**对齐、切段与加载期采样**：按统一采集时间 `int64 ns` 做最近邻匹配，等距取较早帧，`delta_ns = 相机 capture_timestamp_ns − 行 source_timestamp_ns`，须满足 `2 × abs(delta_ns) ≤ sampling_period_ns`。标称定频相机取 `nominal_config`（向下取整正整数 ns）；真实变帧率按稳定区间有效间隔中位数取 `measured_median`（排除停机间断并标 `timestamps_uniform=false`）。任一路无合格帧时登记 `gap/excluded` 并物理切分训练 Parquet、episodes 与行映射（回指同一 `source_episode_uid`，完整视频不复制）；编码/尺寸/色彩变化或时间非单调时新开媒体段。`time.storage_resample=none`，目标训练频率、ROI 裁剪和模型输入缩放均在加载期于有效子段内完成。

**发布清单、原子发布与防泄漏**：`platform_manifest.json` 覆盖包内全部有效文件（排除自身和 `_SUCCESS`），记录 `counts`（`episodes, frames, mp4, parquet, training_parquet, frame_indices, numeric_stream_tables`）、`generator_commit`、`fingerprint_algorithm="sha256:canonical-json-v1"` 与 `dataset_fingerprint`（按路径分段排序后的 `[{path,size,sha256}]` canonical JSON 的 SHA-256）。同一存储挂载点内先写暂存目录，核对通过并 fsync 后原子 `rename` 至正式路径并写 `_SUCCESS`，**不强制检查 POSIX `0644/0755` 权限**。跨子段/跨包的 train/val/test 划分必须按 `source_episode_uid` 隔离，禁止同一母 episode 的子段跨划分泄漏。

# 消息规范与事件格式（零自定义 ROS 消息）

全链路**不引入自定义 ROS 2 `.msg` 包**：采集机、开发机与转换机均无需编译和维护额外 colcon 消息包。高频 RGB 使用 `foxglove_msgs/msg/CompressedVideo`，其余通道全部复用 ROS 2 官方标准消息（`JointState`、`PoseStamped`、`TwistStamped`、`WrenchStamped`、`Image`、`CompressedImage`、`PointCloud2`、`CameraInfo`、`Imu`、`Odometry`、`TFMessage`、`DiagnosticArray`、`String` 等）。MCAP 文件内已自动嵌入完整 Schema，目录中不再维护 `schemas/`。

```plaintext
events.jsonl（可选，每行一条 JSON；若写入 MCAP /recording/events 则用 std_msgs/msg/String 承载同结构 JSON）
  {"event_id":"...", "event_type":"...", "phase":"start|end|instant", "severity":"info|warning|error|fatal",
   "stamp_ns":1700000000000000000, "device_id":"...", "topic":"...", "error_code":"", "description":""}

clock_mapping.yaml（位于 _shared/configs/；若运行期发布 /recording/clock_mapping 则用 std_msgs/msg/String 承载同结构 JSON）
  {"source_clock_id":"...", "method":"ptp|ntp|monotonic_anchor", "valid_from_ns":...,
   "raw_reference":..., "unix_reference_ns":..., "scale_ns_per_tick":1.0, "sync_state":"locked", "uncertainty_ns":1000000}
```

---

## E.1 schema_version=2：最小完整协议示例

以下为供校验器集成测试与研发对照的精简 `meta/platform_protocol.json` 模板（`example_only=true`，不塞入 CI 校验报告、构建日志或额外 ROS 消息定义目录）：

```json
{
  "schema_version": 2,
  "example_only": true,
  "protocol_id": "example_dual_joint_native_absolute/v2",
  "embodiment": "example_dual_joint",
  "hardware": {"robot_model": "example_two_joint_device", "firmware": "EXAMPLE_VERSION", "calibration_version": "example-calib-v1"},
  "cameras": {"head": "observation.images.head"},
  "cameras_hardware": {
    "observation.images.head": {"camera_id": "rig_cam_head", "device_id": "rig", "sensor_id": "rig_cam_head", "serial": "EXAMPLE_rig_cam_head", "role": "head"}
  },
  "cameras_unused": [],
  "state_spec": [
    {"index": 0, "name": "left_joint1.position", "class": "joint_pos", "unit": "rad", "frame": "joint", "reference": "absolute", "block": "left_arm"},
    {"index": 1, "name": "right_joint1.position", "class": "joint_pos", "unit": "rad", "frame": "joint", "reference": "absolute", "block": "right_arm"}
  ],
  "action_spec": [
    {"index": 0, "name": "left_joint1.position", "class": "joint_pos", "unit": "rad", "frame": "joint", "reference": "absolute", "block": "left_arm"},
    {"index": 1, "name": "right_joint1.position", "class": "joint_pos", "unit": "rad", "frame": "joint", "reference": "absolute", "block": "right_arm"}
  ],
  "joint_blocks": [{"name": "left_arm", "size": 1}, {"name": "right_arm", "size": 1}],
  "action_space": {"kind": "absolute", "target": "joint_position", "reference": "joint", "delta_applied_by": "training"},
  "time": {
    "reference_stream": "example_state",
    "nominal_fps": 30,
    "fps_semantics": "nominal_reference_rate",
    "timestamps_uniform": false,
    "timestamp_source": "source_timestamp_ns",
    "time_calculation_dtype": "int64_ns",
    "storage_resample": "none",
    "native_fps": {"rig_cam_head": 30},
    "period_source": "nominal_config",
    "training_plan_ref": "load_sampling"
  },
  "frame_indexing": {
    "metadata": "meta/platform_index.json",
    "segments": "meta/platform_segments.jsonl",
    "mapping_mode": "native_indexed",
    "source_key": ["source_episode_uid", "camera_id", "media_segment_index"],
    "row_map_key": ["episode_index", "camera_id"],
    "row_index_semantics": "episode_local_frame_index",
    "tie_break": "earlier",
    "tolerance_source": "per_camera_period",
    "tolerance_rule": "2*abs(delta_ns)<=sampling_period_ns",
    "max_abs_delta_ns_by_camera": {"rig_cam_head": null},
    "audit_status": "example_not_measured"
  },
  "load_sampling": {
    "target_fps": 30,
    "image": "nearest",
    "state": "linear",
    "action": "previous",
    "discrete": "previous",
    "rotation": "slerp",
    "on_gap": "split_training_parquet_keep_source_video",
    "cross_segment_horizon": false,
    "plan_version": "native-sampling-v2",
    "plan_id": "EXAMPLE_PLAN_ID",
    "runtime_video_scan": false,
    "grid_interval": "half_open",
    "grid_arithmetic": "rational",
    "action_horizon_boundary": "pad_with_mask",
    "numeric_limits": {"observation.state": {"max_bracket_span_ns": 100000000}, "action": {"max_age_ns": 10000000}}
  },
  "stage": {"coarse_vocab_id": null, "fine_vocab_id": null, "task_index_carries_stage": false},
  "quality_tier": "h264_role_crf18_16",
  "quality_status": "not_evaluated",
  "config_compliance": {
    "status": "example_not_validated",
    "required_profile": "x264_medium_role18_16_gop30_b0_v1",
    "fallback": {"enabled": false, "crf": 20, "approved_by": null, "approval_ref": null, "reason": null, "scope": null}
  },
  "video": {
    "observation.images.head": {
      "codec": "h264",
      "encoder": "libx264",
      "preset": "medium",
      "rc": "crf",
      "crf": 18,
      "psy_rd": 1.0,
      "psy_trellis": 0.0,
      "pix_fmt": "yuv420p",
      "width": 640,
      "height": 400,
      "bframes": 0,
      "scenecut": 0,
      "open_gop": false,
      "keyint_declared": 30,
      "color": {"range": "limited", "matrix": "bt709", "primaries": "bt709", "transfer": "bt709", "source": "_shared/devices.yaml"},
      "publication": {
        "max_long_edge": 640,
        "allow_upscale": false,
        "mode": "remux",
        "reencoded": false,
        "sources_ref": "meta/platform_index.json#/sources",
        "color_container_box": "colr/nclx",
        "color_validation": "passed"
      }
    }
  },
  "preprocessing": {
    "execution": "load_time",
    "resize": "letterbox",
    "input_size": [224, 224],
    "pad_value": 0,
    "align": "center",
    "stored_crop": false,
    "stored_resize": false,
    "stored_decimation": false,
    "action_transform": {"kind": "absolute_to_delta", "indices": [0, 1], "reference": "observation.state_at_target_time", "order": "after_sampling_before_norm"}
  },
  "lineage": {
    "source_dataset_id": "example-archive",
    "source_episode_uid": "example-source-000001",
    "derivation": {
      "rgb": "remux",
      "depth_uint16": "optional_rvl_to_png_with_roundtrip",
      "numerics": "native_reference_rows_and_full_native_streams",
      "training_episode_split": "physical_parquet_only"
    },
    "generator": {"name": "mcap2lerobot", "version": "2.0.0", "commit": "EXAMPLE_COMMIT"},
    "status": "example_not_verified"
  },
  "compatibility": {
    "base_format": "lerobot_v2.1",
    "unmodified_official_tools_supported": false,
    "loader_required": "platform_native_indexed_v2",
    "loader_version": "EXAMPLE_VERSION"
  },
  "integrity": {
    "manifest": "meta/platform_manifest.json",
    "validation_profile": "native_indexed_v2"
  },
  "numeric_sources": {
    "observation.state": {
      "stream_id": "example_state",
      "field_selector": ["position[0]", "position[1]"],
      "assembly": "native_joint_sample",
      "payload_encoding": "ros2_cdr",
      "unit_conversion": "identity_rad",
      "training_dtype": "float32",
      "topic": "/devices/rig/state/joints"
    },
    "action": {
      "stream_id": "example_command",
      "field_selector": ["position[0]", "position[1]"],
      "assembly": "load_time",
      "payload_encoding": "ros2_cdr",
      "unit_conversion": "identity_rad",
      "training_dtype": "float32",
      "action_stage": "command",
      "topic": "/devices/rig/action/command"
    }
  },
  "statistics": {
    "scope": "native_samples_in_training_segment",
    "feature_counts": "per_feature_native_count",
    "null_reference_vectors": "exclude_do_not_fill_zero"
  }
}
```
