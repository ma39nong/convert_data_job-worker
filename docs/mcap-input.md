# 第一阶段：MCAP 原包输入，保持现有 LeRobot 输出

本阶段适用于 `auto-convert-transfer-ui`。新增任务默认 MCAP；历史任务缺少格式字段时仍按 ROSbag（SQLite3）处理，保留原路径、版本和队列身份。左侧“采集原包格式”可选择 MCAP / ROSbag，需正常停止、保存后重新开始。格式变化使用独立运行版本，不将历史已完成任务当作新格式重跑。

自动路径：原包为 `/data/data-demo/real/<project>/data/{mcap|rosbag}/<robot>/<scene>/{A,B,C,D}`；完整 LeRobot、normal 和 speedup 路径保持原设置。原 ROSbag 目录不迁移、不删除。

## 输入与清洗

选择包含 A/B 的场景父目录或单独 A/B 目录。C/D 会在场景下发现，只做原包归档，不转换、不计入 A+B 封包数。第一阶段录制目录名支持 `episode123`、`ep_001`、`ep-001`、`ep001`，维持现有数字范围批次命名；尚不接收任意无编号 UUID 目录或跨日期/session 的递归混合输入。

MCAP episode 需要 `metadata.yaml`（`storage_identifier: mcap`，文件清单与实际分卷一致），以及完整录制收尾标记。新采集使用 `manifest.status=complete` 和 `episode.json` 的 `episode_uid/start_time_ns/end_time_ns`；仍带旧 `collection_state.json` 的 MCAP 也可兼容。未收尾、缺分卷、CRC/消息数异常时保留原包。A/B 校验 ROS2 profile、嵌入 ROS2 CDR schema、Zstd Chunk CRC、Summary CRC、索引和实际消息数；这不是对录制器版本做完整上线认证。C/D 不读消息内容、CRC或转换质量，只检查来源稳定、录制完成与备份文件/共享资产完整性。

A/B 只读解码 MCAP，建立临时处理视图后复用既有清洗、转换及独立验证。Foxglove `CompressedVideo` 的 H.264 从带头的原始码流顺序解码，先解码再裁剪，避免删除 IDR 后使后续 P 帧失效；`timestamp` 与 `publish_time` 必须一致。整数 RVL 深度按提供的校验包中的解码器无损读取。RGB/深度/触觉的拍摄时间、其他消息接收时间继续遵守原裁剪规则。临时视图不作为原包上传，并在操作结束后删除；解码视图会占用临时磁盘空间，不承诺 MCAP 文件大小就是处理工作区大小。

输出仍是原有 30Hz、有完整数值 state/action 的 LeRobot；Wuji 108/54、Sharpa 116/58、双臂静止 100ms/1e-4rad、严格新鲜度与质量阈值不变。normal/speedup 的算法和 native training recipe 未修改。

## 新话题与设备映射

采集规范改变了话题和消息布局，不能只改文件后缀。兼容原有话题的 MCAP 可直接处理。对于已经在 `devices.yaml` 声明 `source_topic` 的通道，自动恢复到现有 contract 中的原话题；相机也可使用明确的角色声明。其他标准设备话题需在 episode 内 `processing.yaml`，或其 `assets.config_ref` 指向的 `configs/processing.yaml` 中明确映射，例如：

```yaml
topic_map:
  /devices/fr3_left/state/joints: /left/franka/joint_states
  /devices/fr3_right/state/joints: /right/franka/joint_states
  /devices/sharpa_left/state/joints: /sharpa/left/joint_states
  /devices/sharpa_right/state/joints: /sharpa/right/joint_states
  /devices/fr3_left/action/command: /teleop/validated_arm_commands
  /devices/fr3_right/action/command: /teleop/validated_arm_commands
  /devices/sharpa_left/action/command: /sharpa/left/command
  /devices/sharpa_right/action/command: /sharpa/right/command
  /devices/rig/cameras/head/depth/image_raw/compressedDepth: /cam0/depth/image_raw
  /recording/arm_command_status: /teleop/arm_command_status
# 仅在名称确实等价时显式声明；绝不按数组下标猜左右或关节顺序。
joint_name_map: {}
```

这是手动配置示例。其他必需触觉通道按同样方式映射到现有机型 contract；所有测量关节的 position/velocity 仍需真实提供。`assets.devices_ref` 指向的设备配置如已声明 RGB 的 `head/wrist_left/wrist_right` 角色，可以分别映射到 cam0/cam2/cam1；未明确声明时须手动映射。新规范的其他扩展模态保留在 MCAP 原包，本阶段只发布现有 LeRobot 支持的必需字段；32FC1 浮点深度不静默量化为uint16，留待新版字段协议适配。

Sharpa 录制器 1.2.0 的四路动作可直接根据设备声明适配：左右臂必须明确来自 `/teleop/validated_arm_commands`、语义为 `gateway_validated_target_not_measured_state`，并给出完整命名映射；每一侧独立保留其原始消息时间，不补另一侧动作。左右手使用 `sdk_submitted_target_not_measured_state`，按关节名处理侧别前缀。单位必须为 rad、目标必须为 absolute。不会把 source、dispatch 快照或实测反馈作为已下发动作。映射只作用于对应动作话题，不改变实测关节名。

现有转换依赖真实的控制接管、命令接受与故障状态，不能从“有动作消息”推断有效或将缺失状态全部填 true。支持采集端使用标准 `std_msgs/msg/String` 记录完整控制状态 JSON，再通过 `topic_map` 映射至原状态通道；JSON 字段须完整对应仓库 `schemas/ArmCommandStatus.msg` / `HandTelemetryStatus.msg`（Header/Time 也是对象，布尔字段必须为布尔值）。这只是转换器内部兼容视图，MCAP 仍无需自定义 ROS 消息。如果新采集端不提供这些信息，应先设计新的状态有效性适配并用真实样本确认，不能绕过检查。缺少映射、测量维数或状态证据时，任务提示错误并保留原包。

## 共享资产归档与删除

按 `episode.json assets` 解析自包含或三级共享引用。仅接收相对路径，拒绝软链接和越过共享/模型根的文件；引用文件有 SHA256 时须一致。外置 `_shared/<64位内容版本>` 与显式模型目录先按原相对关系上传，只上传该 episode 实际引用的版本，不把其他版本混进同一次共享目录备份。旧无内容版本的 `_shared` 布局保持兼容。整目录远端清单/SHA256 和凭据确认后再上传该 episode。远端引用必须落在配置的 MCAP 根内；已有同名不同内容的共享目录报冲突保留，不覆盖。不同 session 使用不同目录/版本，不能把不同标定静默复用到同名 `_shared`。

成功删除本机单条原包前，必须确认 episode 和外置共享资产的远端完整备份。恢复删除时也重新核验共享资产。共享配置/模型本身不随单条 episode 删除。A/B 仍先确保本地转换安全入批；C/D 在原包和共享资产备份确认后按开关释放。完整 LeRobot 与两训练版本按原有交付完成后清理规则执行。

本阶段外置共享资产上传使用 GUI 上传角色；旧 CLI 挂载上传器遇到该类 MCAP 会保留原包并明确提示使用 GUI，避免只备份 data.mcap 就误删。

## 与附件第二阶段的区别及验收

附件《数据格式要求》及 `lerobot-conformance` 的 `native_indexed_v2` 另行开发：原生频率、异步 state/action nullable、streams/indices、原生视频 remux、最近邻行映射等尚未加入当前训练链路。本阶段的 RGB 仍按现有 30Hz 转换流程编码，不能声称通过新版 remux/原生索引发布规范。`recorder-conformance` 用于录制器上线认证，不作为 C/D 日常质量门禁；用户提供的两个检查包保存在本次 outputs 参考目录，未安装为全局 skill 或接管现有流程。

新增回归使用真实 ROS2 CDR/MCAP/Zstd、标准 String 状态、H264 视频和共享引用，验证源文件不变、完整 LeRobot→normal/speedup 交付、原包删除、CRC/完成标记/缺状态拒绝、共享远端损坏时保留等行为。

2026-11-30 已用用户提供的 A90/B96/C97/D101 真实样包验证完整文件清单、MCAP CRC/计数及共享引用。D101 的只读兼容视图已通过数值流和必需 RGB/头部深度/十指触觉读取检查；这不是清洗、30Hz 对齐或训练发布的整链验收。该次验收按默认必需触觉合同检查，因此未启用触觉的 A90/B96 只归档并报告缺失通道。随后用户明确要求三个高级开关同时接入实际转换：在 GUI 中取消“转换双手触觉”并保存后，可按不含触觉字段的合同转换此类录制；仍勾选时按右侧策略处理缺失：默认“报错”排除整条并继续下一条，“跳过”补零并记录未采集标记。头部/腕部深度同样按各自开关和策略读取、校验及输出，已采集流的质量规则不变。补零形状与标记详见 `gui.md`。C97 的执行结果 FAILED 与录制 manifest complete 分开处理，不改写原始执行记录。C/D 正式运行依然只做原包归档，不自动转换。以上不构成录制器完整认证，也不代表已符合第二阶段原生发布规范。

MCAP Python API 依据：[官方 ROS2 读写说明](https://mcap.dev/docs/python/ros2_noenv_example)、[Reader API](https://mcap.dev/docs/python/mcap-apidoc/mcap.reader)。

## 新版原生输出（2026-12）

上文“第二阶段另行开发”描述的是旧30Hz分支行为。现在普通GUI使用
`native_indexed_v2` 作为MCAP新任务的固定母本合同，不再提供左侧输出格式下拉框；保存设置中没有 `output_profile`
的历史任务仍解释为 `legacy_30hz_v1`，其旧队列和版本指纹不变。原生模式仅接收MCAP，
不把SQLite历史包伪装成原生MCAP。不需要DAgger标签、接管分段、轮次或任务时限。

原生流程使用原包自报录制器版本和共享配置作比较依据，运行所附录制端完整S1核验
（深度逐帧解码）；这不等于S2/S3/S4故障实验认证或人工批准。
导出保留原始视频时钟、完整原生state/action CDR流、相机帧表和子段索引；
训练Parquet的异步state/action为null，由加载器按关节名组装。
Sharpa为58维位置，Wuji为54维位置；旧格式116/58与108/54合同不变。
相机身份取实际配置，视频只在长边超过640时按规范缩小，否则remux。

原版成品核验报告和`convest_native_compat_v1`修复版报告分别保留；修复仅涉及
序列号别名及子段边界最近邻查找，范围和原文SHA逐次登记。不把修复版写成
“未修改原版通过”。失败保留原包及partial报告，不封批、不交付失败成品。
核验器原文在`tools/conformance`，不得为了让样本通过修改其标准。

勾选的深度/触觉以实际CDR流保留在streams，`processing/<uid>/modalities.json`
登记采集话题和选择。未采集不生成零帧，不沿用旧格式补零策略；RGB与必要关节流
缺失则明确失败。原始MCAP仍包含未选输出模态。

所有所选转换类别共同累计条数，按类别分别收集独立已核验包；到条数、24小时或
点击“立即上传”封批。202保存原始MCAP及原生LeRobot母本，后者放在
`<lerobot_root>/native-indexed-v2/<类别>/archive-<来源指纹>`。
来源指纹绑定UID、原包manifest SHA、输出模态及代码版本，不包含训练Hz；
本机共享归档凭据登记在`outputs/gui/native-archives/`，换档先重核已有202原生母本，
不覆盖或重复上传它。凭据丢失/远端冲突时保留本机并报错，不用新版本覆盖母本。

右侧“训练采样率”选择30、20、10Hz，默认30。使用配套普通加载器对齐，再实际生成：
`<normal_root>/<类别>/<批次>`和
`<speedup_root>/<类别>/<批次>`，不再只交付加载计划。
不自动加入30hz/20hz/10hz目录；频率只控制对齐参数。换档后的存储位置由用户自行选择。
202母本保留原始时钟，训练Parquet/MP4均使用所选统一频率，两个版本的fps相同；
speedup由既有AdaTempo减少时长/帧数，不能把改播放fps当加速。
保留真实源UID、母本指纹、源数值时间/观测动作索引和视频帧/PTS映射。
训练normal不含深度/触觉，state/action保持原生位置合同（Sharpa58/58、Wuji54/54）；
旧格式116/58与108/54不改变，旧模型的数据维度配置不能仅按文件夹名字推断。
这是`aligned_lerobot_v21`派生合同，原生规范两套核验适用于202母本；
派生成品另做全量数值、维数、时间网格、视频PTS/帧数与清单校验，不假称其为原生存储认证。
OSS仍沿用完整SHA、中转原子发布及最终凭据流程。两版和审计附件分别验收后才释放本机大文件。

独立从已下载/挂载的202原生母本重新派生（无需MCAP）：

```bash
PYTHONPATH=outputs/gui/native-runtime:src .venv/bin/python -m convest.native.training \
  /path/to/verified-native-bundle-or-collection --out /path/to/new-pair --fps 20
```

双臂静止清洗复用原100ms/1e-4rad及接收时间，数值新鲜度不超过原150ms；
相机按半周期容差选帧，加载采样缺口拆段，训练对齐不会产生新的真实拍摄信息。
没有DAgger动作权重、标签、接管前窗口或BC/RECAP规则。

原包按类别授权，仅完整备份、共享资产验证及转换安全封批后删除；转换失败的原包保留。
原生本机data/videos/streams/indices仅在202、训练端及需要的原包备份均核验后释放，
元数据、原版/修复版报告、清单和交付凭据保留。断点续传/恢复清理前重核远端文件。
只归档的C/D类别不跑两套内容核验；D勾选转换时才进入原生核验与转换。

首次部署运行`./scripts/setup_native_runtime.sh`，准备独立PyAV17及核验器依赖。
不会升级原30Hz的PyAV14环境。可通过`GUI_NATIVE_SITE`指定该隔离运行库目录。
本地专项测试：

```bash
PYTHONPATH=outputs/gui/native-runtime:src .venv/bin/python -m pytest tests/test_gui_native.py -q
```
