# Franka–Sharpa DAgger 转换工作台

本分支 `dagger-convert-ui` 基于 `auto-convert-transfer-ui` 的 `30739ed`。普通转换工作台保留在 `/`，DAgger 独立入口为 `/dagger`，默认本机地址 `http://127.0.0.1:8770/dagger`。状态目录独立为 `outputs/dagger-ui`，不会接管 subtask 分支的工作区、普通清洗队列或部署控制服务。

## 操作方式

双击桌面的 **DAgger 数据转换**（安装脚本为 `scripts/install_dagger_launcher.py`，只新增独立快捷方式）。打开后：

1. 选择包含 A/B/C/D 子目录的本地 MCAP 分类目录，以及本地成品目录。也可以直接选择其中一个等级目录。
2. 选择 BC、RECAP，三路或四路，确认服务器与目标路径；分别点击 202、28 的“测试连接”，核对 SSH、Python 和 rsync 可用。连接测试不上传文件、不检查目标目录写权限。默认封批阈值 **20 条唯一的、可导出的原始录制**，可以修改。
3. 点 **保存设置 → 开始自动处理**。已收尾且已评价的原包自动发现；ABCD 原包逐条归档，不等满 20 条。只有 AB 进入训练转换。
4. 未满阈值时可点 **立即封批上传**，处理完当前作业后封存已有成品。**停止并收尾**等待当前作业结束；修正输入或设置后可 **修正后重试**。
5. 点击记录中的 **预览 BC / RECAP**，查看实际接管次数、逐段粗阶段和对应视角视频，可以定位到阶段起点。

本版本只生成和上传 **normal**。speedup 路径仅预留，不调用普通流程的删除静止或加速算法。原始 MCAP 和本地成品均保留，没有自动删除分支。

## 默认存放位置（全部可编辑）

| 内容 | 目标根目录 | 根目录下结构 |
|---|---|---|
| 202 原始 MCAP | `/data/data-demo/real/tomato/data/mcap/sharpa/full-block-more/dagger-data-early` | `A或B或C或D/原录制名_来源版本/`；共享资产保留相对引用层级 |
| 202 LeRobot | `/data/data-demo/real/tomato/data/lerobot/sharpa/full-block-more/dagger-data-early` | `BC或RECAP/three-view或four-view/A或B/批次/` |
| 28 normal | `/mnt/data/train_platform/datasets/tomato_sharpa/normal/full-block-more/dagger/dagger-data-early` | 同上 |

202 使用 `user@192.168.10.202:22`，28 默认使用 SSH 别名 `28`、用户 `mengxiang`、端口 `28`。界面支持分别浏览本地与远端目录；不存在的目标目录也可以直接填写。保留既有 SSH 密钥与主机校验设置，上传失败在记录中显示，不在网页索取密码。

批次 ID 包含日期、处理配置/代码版本、序号和来源条数，避免不同配置输出撞名。一次封批可以产生 BC/A、BC/B、RECAP/A、RECAP/B 多个独立 LeRobot 数据集。结果未知的录制只可能导出有效 BC 纠偏，不进入 RECAP。C、D 始终只有原包归档。

## 粗阶段标注

参照 `subtasks-data-convert` 的 `src/convest/subtasks/delivery.py` 导出约定：

- Parquet 逐帧 `coarse_stage_index` 是 **从 1 开始的时序段号**，不是类别编号。`task_index` 对应 `meta/tasks.jsonl`。
- `pickup / harvest / adjust / return` 使用该分支的英文粗阶段 Prompt；两次 harvest 保留不同的段号和原始 `recorded_stage`。
- 每条成品有 `stage_annotations.json`、`meta/subtask_prompts.json`。多轨迹批次另将各条标注放在 `annotations/subtasks/coarse/episode_XXXXXX.json`，根文件索引各条轨迹。
- 五阶段与七阶段 ID 按显式映射处理。标签来源为 **实际生效**的 `/recording/control_context`，接管期间继承当时阶段；分类器建议不作为阶段生效证据。
- 标签标记 `annotation_source=executed_control_context`、`reviewed=false`，并保存原阶段、原 Prompt、源时间和 UID。它说明控制器认为当前处于什么阶段，不能代替人工判断实际采摘动作是否与阶段相符。
- 没有阶段记录或无法识别的阶段会提示修正，不靠目录名、视频或分类器建议猜测。

## 三路和四路

当前部署标准原包记录的是三路 RGB：cam0 头部、cam1 右腕、cam2 左腕。转换读取 MCAP 内嵌视频类型和设备映射，输出 `observation.images.cam0/cam1/cam2`，每路解码与数值帧回读核对。

**四路**在三路基础上生成 `observation.images.interaction`（224×224）。它是 interaction ROI，不是第四台相机；需要在高级设置中选择审核过的定位器目录、真实 canonical58 的 `norm_stats.json` 以及具有 torch/torchvision/OpenCV/PyAV 的 Python 环境。定位器目录包含 `model.pt`、`primary/model.pt`、`receipt.json`，哈希必须与已审核版本相符。转换器不会伪造状态统计。默认视觉环境为本机已有的 `sharpa-pi05/.venv`，运行的是本仓库内的 ROI 实现，不导入部署仓库运行代码。

ROI 使用导出 cam0 视频的当前帧和对应当前状态，未读取未来帧。逐帧记录检测/跟踪/整图回退、`local_roi_valid`、源时间；记录代码版本、两套权重及 receipt 和归一化参数哈希。回退整图会如实标注。离线处理使用源时钟判断重置，避免机器运行快慢改变跟踪边界。该流程没有保证与部署前原始像素逐字节相同（cam0 已转码），也不声称其标签已经人工复核。

## 验收与纠偏监督

自动验收直接调用本仓库 MCAP 完整性检查（Zstd、CRC、索引、CDR schema、源时间、精确清单、SHA、共享资产），再核对 DAgger 结构化评价、任务卡、失败编码、接管起止、模式与归属、实际动作和状态流、checkpoint 来源。报告绑定当前 episode UID 与 manifest 哈希。人工回放复核不会被自动标为通过。执行中断不等于文件损坏：原包完整、已明确评价为任务失败且保留真实结束原因的 AB 失败轨迹可以进入验收；录制损坏、未说明的执行异常或 C/D 不会进入训练转换。

动作顺序固定 58 维：左臂 7、左手 22、右臂 7、右手 22；来自实际下发目标，不能用测量状态替代动作。默认规则：

| 区间 | BC | RECAP |
|---|---|---|
| 实际人工纠偏 | 有效的人工控制部位参与监督 | 同左 |
| 左侧人工、右侧保持 | 左侧监督，右侧掩码为 0 | 同左 |
| 保持、恢复等待、断档 | 保留原时间，动作监督排除 | 同左 |
| 每次开始跟随前 0.3 秒 | 排除，可在界面调整 | 同左 |
| 接管前 1 秒策略动作 | 排除，可调整时长 | 保留 |
| 其他自主策略片段 | 默认排除 | 保留并附任务结果 |

保留完整的 30Hz 观测时间轴和原始纳秒时间，使用 `dagger.action_mask`、`dagger.action_weight`、`dagger.max_horizon` 及排除区间表达有效监督。**不是把整段接管当作示教，也不是删帧压缩后拼接。**每次跟随、保持、接管编号、阶段/执行代次或原生流断档都会截断动作窗口。接管次数来自事件，不设 2 次或 5 次限制。

RECAP 另有任务成功信息和剩余有效步数，advantage 由训练端计算。动作统计按有效动作维度计算，右侧保持不进入专家动作归一化。

**训练读取器必须使用上述掩码和窗口边界。**仓库提供 `convest.dagger.export.load_action_chunk(..., episode_index=...)` 作为可测试的读取原语，支持封批后的多轨迹数据。归一化应使用 `load_training_stats()` 读取 `meta/stats.json` 中按动作维度汇总的统计；普通 LeRobot 默认汇总不会使用 `dimension_count`。直接交给忽略 DAgger 字段的普通 LeRobot/π0.5 训练脚本会产生错误监督；本次没有修改外部训练仓库，也没有声称已完成真实模型训练。

## 原包标注缺失

界面的可选“旧包缺失的任务设置”默认关闭。确认真实轮次、场景、采摘任务和超时时长后，只补齐缺失项，不覆盖已有记录，原 MCAP 不修改；成品保存 `annotation_enrichment.json` 记录来源及原 episode 哈希。整串和单颗采摘可直接选择中文任务，界面展示对应的完成条件，也可选择其它任务自行说明；这不是逐条录制的成败评价。轮次首次填1，重新训练后下一轮采集可填2，不是接管次数。场景分别为常规 ID、新条件 OOD、复现 replay。超时时长是数据任务定义，不会修改机器人控制时限。界面不收集操作员，不补写该字段；已有历史记录保持原样。其他缺失（动作、阶段、接管记录或失败编码）不能用该选项猜造。

## 恢复和验证

工作进程使用独立锁和持久队列。上传采用现有 SSH/rsync + SHA256 远端提交协议，失败续传，成功成品不会重复转换；只有完整回读通过后才发布批次。目录和成品都附校验清单，未完成输出留在 `.partial` 供诊断，不会自动发布。

本次开发验证使用自有合成 ROS2 CDR MCAP、独立 H264 三路图像、3/5 次接管和多阶段。覆盖原包不可变、AB/CD 分流、手动封批、未知结果、显式补齐、动作窗口/右侧保持、双服务器重试、重启恢复、HTTP 校验与已有普通 GUI/MCAP 回归。四路运行了审核定位器的 CPU 三帧冒烟测试和完整 BC/RECAP 导出封批（明确使用测试状态统计，仅验证机制，不代表真机裁剪质量）；另使用已安装的 LeRobot v2.1 读取视频、阶段、Prompt 和动作窗口。202/28 实际上传与回读只放在各目标根目录 `.verification/dagger-ui-check-...`，没有混入正式 A/B 训练批次。完整本地证据在 `outputs/dagger-validation/`（不提交原包、视频或权重）。


## 本机四路预配置（2026-12-01）

当前部署为 in-hand119 / 20000。已在本机找到其训练资产中的真实参数，SHA256 `8b06358841e0570ff842883ab8a49a0fd3c9be7b68b59820d93741cd8a06ccde`，与部署验证报告一致，并复制到独立 `outputs/dagger-ui/resources/inhand119/norm_stats.json`。定位器及 Python 视觉环境通过检查；本机保存的默认导出选择已设为四路。原始模型参数未修改，资源不随 Git 上传。

日常只需选择原包目录、确认三路或四路并保存开始。高级设置默认折叠，0.3秒/1秒等使用既定值，不需要逐项填写。四路在页面加载、切换到四路或点击“重新检查四路配置”时检查定位器版本、配套58维状态参数和 Python 视觉依赖；开始处理前再检查一次，不齐全就不给出“已就绪”状态。三路不依赖这些 ROI 资源。

自动寻找默认参数时仅接受上述已核对哈希的本地资源；更换部署模型后应重新核对其配套参数，不能任取另一份同为58维的统计代替。
