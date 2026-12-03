# 检查范围与证据

| 核验对象 | 程序直接读取与核对 | 边界与外部复核 |
| --- | --- | --- |
| 存量包（legacy） | v2.1 元数据、每个 Parquet 的实际行数和向量、局部/全局索引、任务引用、逐路完整解码与帧数、完成标记 | 未知血缘保留 `unresolved`；未补齐协议的旧包不凭路径推断相机左右和动作语义 |
| 新包物理结构（`native_indexed_v2`） | 母视频/媒体段、精简 `frames.parquet`（5 列）、每子段 Parquet、分段与排除区间、定长 `row_to_frame.npy`（小端结构化 dtype）、最近邻及同距选早、半周期容差、VFR 中位数重算、包级最大偏差 | 加载期目标网格、随机 seek、horizon 边界与训练 norm 在实际加载器中复核 |
| RGB | 全部帧完整解码；640 长边公式；SPS/VUI 与 MP4 `colr(nclx)` 色彩四项非 `unspecified`；FFmpeg 与 PyAV 独立 RGB 复核允许 ≤ 2 码值舍入容差；辅助相机（`aux_*`）默认 CRF 16/18 自动放行并与母版 `devices.yaml` 交叉核对；直接校验 MP4 内嵌 x264 SEI（不强制包内附带构建日志或 probe JSON） | 仅 CRF 20 空间退让档需结合审批原件复核；有损缩小段核对目标尺寸、标准滤镜、帧数、时间与无损坏帧，不要求单线程逐比特重放 |
| 状态、动作与触觉 | `state/action` 精度与宽度、异步 `load_time` 列为 `null`、精简 `streams/*.parquet`（4 列，元数据统一在 `platform_index.json` 登记，零自定义 ROS 消息）；提供母 MCAP 时逐样本比对原始 CDR，支持单流与双臂/双手多流分块（`numeric_sources` 列表）状态/动作原生统计自动复算，以及标准 ROS 2 消息（`JointState` / `PoseStamped` / `WrenchStamped` / `Image`）向量投影 | 非恒等自定义单位换算与标定语义结合设备配置复核；`hardware.firmware` 与 MCAP 对齐为可选字段 |
| 深度 | 支持原生 CDR 比对与整数深度 RVL→16-bit PNG 全量逐像素回读（uint16、尺寸、单位和 `invalid_policy`） | 32FC1 走原始 CDR 字节比对覆盖 float32 位模式 |
| 元数据与发布 | `_SUCCESS` 标记（`--phase published`）、全包有效文件集合/大小/SHA-256、计数、`sha256:canonical-json-v1` 指纹、读取期间并发修改检测；**不强制检查 `0644/0755` POSIX 权限** | 同挂载点 `fsync` + 原子 `rename` 顺序结合部署环境验证 |
| 数据划分 | `--split-plan PLAN.jsonl` 按 `source_episode_uid` 核对跨子段/跨包 train/val/test 防泄漏 | 确认划分计划覆盖全部拟训练包与派生版本 |

## 外部输入

### `--archive <episode_dir>`（可重复）

传入原始 ROS 2 MCAP episode 目录（含 `episode.json`、`data.mcap` 或 `data_*.mcap`，以及本目录或 `../_shared/devices.yaml`；**不再需要 `sample_index.parquet` 或 `SampleTiming`**）。工具按母 `episode_uid` 关联，直接按 `topic` 扫描 MCAP 并用 `msg.publish_time`（统一采集时间）与 `msg.log_time`（接收时间）逐帧核对。

### 转换后 `SC-S7-001` 判据（`mode=remux`）

| 核对内容 | 判据 |
| --- | --- |
| 内容与顺序 | 按母 episode、相机 topic 和媒体段核对全部帧：H.264 VCL 字节与顺序、SPS/PPS 参数集、解码后 YUV 平面均须与母版一致；全部媒体段合起来完整覆盖该归档通道 |
| 色彩 | 核对归档 `devices.yaml`、归档与 MP4 码流 SPS/VUI、MP4 `colr(nclx)` 四项色彩完全一致 |
| 时间 | 实际样本 `DTS == PTS`、严格递增；普通 MP4 `stts/ctts` 或分片 MP4 `trun/tfhd/trex` 正时长且零显示偏移；以每段首帧为原点，相对 PTS 与母 MCAP `publish_time` 差 ≤ 1 tick |

### `--split-plan PLAN.jsonl`

每行包含 `package`、`episode_index` 和 `split`（可选 `source_episode_uid`），相对包路径以计划文件所在目录为准：

```json
{"package":"./package-A","episode_index":0,"split":"train"}
{"package":"./package-B","episode_index":0,"split":"val"}
```

运行回归测试：`python -B -m unittest discover -s tests -v`（仅在临时目录生成样本）。
