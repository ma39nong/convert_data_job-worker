# Franka–Sharpa DAgger 转换工作台

本分支 `dagger-convert-ui` 基于 `auto-convert-transfer-ui` 的 `30739ed`。普通转换工作台保留在 `/`，DAgger 独立入口为 `/dagger`，默认本机地址 `http://127.0.0.1:8770/dagger`。状态目录独立为 `outputs/dagger-ui`，不会接管 subtask 分支的工作区、普通清洗队列或部署控制服务。

## 操作方式

双击桌面的 **DAgger 数据转换**（安装脚本为 `scripts/install_dagger_launcher.py`，只新增独立快捷方式）。打开后：

1. 选择包含 A/B/C/D 子目录的本地 MCAP 分类目录，以及本地成品目录。也可以直接选择其中一个等级目录。
2. 选择 BC、RECAP，三路或四路，确认服务器与目标路径；分别点击 202、28 的“测试连接”，核对 SSH、Python 和 rsync 可用。连接测试不上传文件、不检查目标目录写权限。默认封批阈值 **20 条唯一的、可导出的原始录制**，可以修改。
3. 点 **保存设置 → 开始自动处理**。文件快照稳定的原包自动发现；ABCD 原包逐条归档，不等满 20 条。只有 AB 进入训练转换。
4. 未满阈值时可点 **立即封批上传**，处理完当前作业后封存已有成品。**停止并收尾**等待当前作业结束；修正输入或设置后可 **修正后重试**。
5. 点击记录中的 **预览 BC / RECAP**，查看实际接管次数、逐段粗阶段和对应视角视频，可以定位到阶段起点。

DAgger 不提供 speedup，也不保留其界面入口；训练数据仅保留 normal。按普通转换的同一套规则清洗双臂静止段，运动片段不加速。原包逐条备份到 202，并复核原包和共享资产；A/B 的所有所选用途转换完成并校验落盘（或明确无有效片段）后释放本机原包，C/D 归档校验后直接释放。失败或待修正的 A/B 保留。LeRobot 在本地攒批；启用原包、202 成品和 28 成品全部上传时，整批 BC/RECAP 在两个目标完成交付并再次校验后，释放批次和对应单条成品的 data/videos。元数据、来源映射、审计、上传凭据以及本机共享资产保留。本地运行、关闭任一成品上传目标时保留成品。清理采用持久化隔离目录日志，支持中断重试；旧任务缺少完整备份凭据时保留并显示清理错误。

## 默认存放位置（全部可编辑）

对已在运行的任务启用及时清理时，可单独保存绑定该任务 `spec.json` SHA 的 `cleanup-policy.json`（`dagger.cleanup.v1`，`delete_downloaded_inputs`、`resume_current_queue` 为布尔值）。只改变本地保留策略时复用原队列，不改写封存处理规格，也不重转已完成录制。原生包独立核验通过、202原包和共享资产回读通过后释放下载副本，不必等BC攒满；转换母本、normal/RECAP及BC临时载荷仍按各自正式交付凭据和远端回读结果释放。配置、来源映射、审计报告、manifest和上传/清理凭据保留；失败、内容变化或凭据不全时保留本地数据。

原生格式的GUI worker与核验器使用同一既有视频运行环境（默认 `outputs/dagger-ui/runtime/site-packages`，可由 `DAGGER_AUDIT_SITE` 指定），防止GUI启动时回落到旧PyAV。旧格式仍沿用原解释器环境；不因此安装或替换系统依赖。

历史数据使用 `dagger-history/` 原样归档，不补齐资产、不改标注、不自动转换。正式清洗配置、扫描和本程序训练加载拒绝该路径及其软链接；独立旧样本回看不受此限制。202旧early根可暂留给正在使用的回看页面的兼容链接，真实目录位于历史归档；生产上传本来就拒绝软链接路径。正式数据仍只进入 `dagger/`，验收数据使用其中 `.verification/` 独立命名空间。

| 内容 | 目标根目录 | 根目录下结构 |
|---|---|---|
| 202 原始 MCAP | `/data/data-demo/real/tomato/data/mcap/sharpa/full-block-more/dagger` | `采集日期/A或B或C或D/原录制名/`；共享资产保留相对引用层级 |
| 202 原生母本 | `/data/data-demo/real/tomato/data/lerobot/sharpa/full-block-more/dagger` | `采集日期/类别/日期_原始起号_原始止号/` |
| 28 normal | `/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/full` | `采集日期/类别/日期_原始起号_原始止号/` |
| 28 BC | `/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/BC` | `采集日期/原因码/日期_原始起号_原始止号/`；每包完整LeRobot |
| 28 RECAP | `/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/RECAP` | `采集日期/类别/日期_原始起号_原始止号/` |

202 使用 `user@192.168.10.202:22`，28 默认使用 SSH 别名 `28`、用户 `mengxiang`、端口 `28`。界面支持分别浏览本地与远端目录；不存在的目标目录也可以直接填写。保留既有 SSH 密钥与主机校验设置，上传失败在记录中显示，不在网页索取密码。

28三个用途复用normal根：`tomato_sharpa/normal/dagger/{full,BC,RECAP}`；full对应完整轨迹、包内variant仍为normal，用途下面再接日期，已有普通示教目录保持，新DAgger路径不含full-block-more。新GUI使用 `directory_layout=date-range-v1`：日期来自原包 `start_time_ns`，按上海时区取录制开始日期，不用处理日期，不猜缺失时间/来源编号。不同日期分批，A/B等类别按各自实际来源范围命名；每包录制数仍为所选转换类别合计，BC每包接管数独立。同日同原因可以包含A/B来源，BC不再套类别层。范围可缺号，来源UID、原始编号、接管编号、行/时间映射仍保留在来源凭据中。同范围再封包追加 `_02` 等，跨任务命名预留记录持久化在runs目录，断线及重启复用已封包路径；远端存在未知冲突时拒绝覆盖。日期变化且已有后一天的待封数据时，会封存前一天不足阈值的余包；最后一天不足阈值可提前封批。旧封存spec缺目录字段时仍为 `legacy-v1`，原目录/队列/凭据不改写；GUI编辑配置升级为新布局，只替换旧内置early/retry路径，自定义路径保留，保存设置后启动新任务，不自动处理或迁移历史数据。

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

当前DAgger专用输出的observation.state与action均为canonical58（不同于普通清洗的116/58）。动作顺序固定 58 维：左臂 7、左手 22、右臂 7、右手 22；来自实际下发目标，不能用测量状态替代动作。默认规则：

| 区间 | BC | RECAP |
|---|---|---|
| 实际人工纠偏 | 有效的人工控制部位参与监督 | 同左 |
| 左侧人工、右侧保持 | 左侧监督，右侧掩码为 0 | 同左 |
| 保持、恢复等待、断档 | 动作监督排除；符合双臂静止规则的内部时段删除 | 同左 |
| 每次开始跟随前 0.3 秒 | 排除，可在界面调整 | 同左 |
| 接管前 1 秒策略动作 | 排除，可调整时长 | 保留 |
| 其他自主策略片段 | 默认排除 | 保留并附任务结果 |

清洗后生成连续的 30Hz 观测时间轴，每帧以 `source_timestamp_ns` 保留对应原始纳秒时间，使用 `dagger.action_mask`、`dagger.action_weight`、`dagger.max_horizon` 及排除区间表达有效监督。整段接管不能直接当作示教。静止删除的连接处以 `dagger.clean_segment_id` 和 `dagger.max_horizon` 截断动作窗口，不跨删除区间监督。每次跟随、保持、接管编号、阶段/执行代次或原生流断档也都会截断动作窗口。接管次数来自事件，不设 2 次或 5 次限制。

RECAP 另有任务成功信息和剩余有效步数，advantage 由训练端计算。动作统计按有效动作维度计算，右侧保持不进入专家动作归一化。

**训练读取器必须使用上述掩码和窗口边界。**仓库提供 `convest.dagger.export.load_action_chunk(..., episode_index=...)` 作为可测试的读取原语，支持封批后的多轨迹数据。归一化应使用 `load_training_stats()` 读取 `meta/dagger_masked_stats.json`（旧包回退 `meta/stats.json`） 中按动作维度汇总的统计；普通 LeRobot 默认汇总不会使用 `dimension_count`。直接交给忽略 DAgger 字段的普通 LeRobot/π0.5 训练脚本会产生错误监督；本次没有修改外部训练仓库，也没有声称已完成真实模型训练。

## 原包标注缺失

轮次、场景、任务时限与任务完成条件不再是日常转换门槛，界面已移除补填表单。原包缺省或null均原样保留，不默认填1/ID/120，也不要求填写操作员。原因登记表及版本引用仍用于核对成功/失败、逐次接管原因；这些真实评价、动作、阶段与接管记录不能猜造。已有非空字段仍校验类型，提供有效时限时才进行超时诊断；没有轮次时不启用按“最新轮次成功”纳入自动段的可选BC路径。旧显式enrichment配置只作兼容，普通流程默认不补填。

## 恢复和验证

工作进程使用独立锁和持久队列。上传采用现有 SSH/rsync + SHA256 远端提交协议，失败续传，成功成品不会重复转换；只有完整回读通过后才发布批次。目录和成品都附校验清单，未完成输出留在 `.partial` 供诊断，不会自动发布。

本次开发验证使用自有合成 ROS2 CDR MCAP、独立 H264 三路图像、3/5 次接管和多阶段。覆盖原包不可变、AB/CD 分流、手动封批、未知结果、显式补齐、动作窗口/右侧保持、双服务器重试、重启恢复、HTTP 校验与已有普通 GUI/MCAP 回归。四路运行了审核定位器的 CPU 三帧冒烟测试和完整 BC/RECAP 导出封批（明确使用测试状态统计，仅验证机制，不代表真机裁剪质量）；另使用已安装的 LeRobot v2.1 读取视频、阶段、Prompt 和动作窗口。202/28 实际上传与回读只放在各目标根目录 `.verification/dagger-ui-check-...`，没有混入正式 A/B 训练批次。完整本地证据在 `outputs/dagger-validation/`（不提交原包、视频或权重）。


## 本机四路预配置（2026-12-01）

当前部署为 in-hand119 / 20000。已在本机找到其训练资产中的真实参数，SHA256 `8b06358841e0570ff842883ab8a49a0fd3c9be7b68b59820d93741cd8a06ccde`，与部署验证报告一致，并复制到独立 `outputs/dagger-ui/resources/inhand119/norm_stats.json`。定位器及 Python 视觉环境通过检查；本机保存的默认导出选择已设为四路。原始模型参数未修改，资源不随 Git 上传。

日常只需选择原包目录、确认三路或四路并保存开始。高级设置默认折叠，0.3秒/1秒等使用既定值，不需要逐项填写。四路在页面加载、切换到四路或点击“重新检查四路配置”时检查定位器版本、配套58维状态参数和 Python 视觉依赖；开始处理前再检查一次，不齐全就不给出“已就绪”状态。三路不依赖这些 ROI 资源。

自动寻找默认参数时仅接受上述已核对哈希的本地资源；更换部署模型后应重新核对其配套参数，不能任取另一份同为58维的统计代替。


## 20条 A 类远端试处理（2026-12-01）

已按编号升序选取 `dagger-data-retry/A` 的20条原包，在202本机只读核对其录制清单SHA256（约9.88GiB），20条通过。DAgger元数据预检均未通过，故尚未运行完整MCAP格式检查、视频训练导出或上传训练成品。界面顶部可查看本次报告和逐条需补齐内容；机器可读报告保存于本机 `outputs/dagger-retry-20/trial-report.json`，不修改远端原包。

部分历史包的粗阶段可从已有事件恢复；质量A不表示任务成功，`task_result=unknown` 也不能猜成 success。共享资源缺失、旧模型来源字段和未记录的逐次接管评价需要分别补齐，不通过自动填默认值绕过验收。

本次从3条包内原始 `run_summary/model_metadata.json` 找回了 in-hand204/15000 模型和其参数哈希，并准备了完全匹配的状态参数。四路转换新增逐包匹配：有已录下的 normalization_sha256 时，只接受哈希相符的配置、管理缓存或对应训练资产；找不到则提示修正，不混用本机另一模型的默认统计。其余未能追溯的模型来源仍待核对。


## 历史数据待复核预览

对于采集时未保存完整评价或共享资源的历史包，本分支提供独立只读预览 `legacy_preview.py`。它提取原包三路 H264 并原样重封装为MP4，保留捕获时间对应的PTS；逐帧回读核对数量和时间。原始关节位置、实际下发记录按原名称压缩保存，控制归属与阶段来自已有事件或控制记录，没有补写成功、失败原因或专家有效性。预览格式是 `dagger.historical.inspection.v1`，不是训练LeRobot包，明确 `training_export_allowed=false`。

本次20条A类在202的独立用户缓存目录中生成预览，原MCAP只读。网页可同步播放头部/右腕/左腕，按已录阶段和人工/保持变化定位；原摄像头帧率和源时间保留，没有做speedup、删除静止段或生成第四路。常规训练导出仍执行原有验收，不因预览可用而自动通过。

本机转换工作台的试处理卡片显示检查结果和“打开历史数据回放”入口。回放服务只绑定202的loopback，经本机SSH隧道访问，没有对外开放网页端口；缓存和连接信息记录在本机 `outputs/dagger-retry-20/remote-preview-job.json`。原始包、生成的视频和临时依赖不提交Git。

本次最终结果：20/20条历史预览就绪，60路视频均经过解码帧数/PTS核对；正式训练成品仍为0条。未记录的任务结果、逐次失败原因等保留未知，不再要求寻找当时未保存的资源来阻断回放。

回放提取后的记录统计：20条均有已录粗阶段，18条有人工控制归属；`episode18`、`episode65` 未记录人工控制。这些是记录存在性统计，不自动判定采摘成败或专家动作质量。

## 普通双臂静止清洗迁移

DAgger 与普通转换共用 `bag_worker.idle_detection.inspect_streams`，不是另写一套近似阈值。读取双臂实测关节位置（每臂7维），在0.1秒窗口内所有14维变化均不超过1e-4弧度，并连续静止超过3帧时，删除内部静止区间。任一手臂运动即保留；手指运动和控制归属不改变此判据。沿用普通转换对录制首尾、无效状态、断档和配对陈旧数据的保护及独立审计。

`meta/trim_report.json` 保存每段原始起止时间和审计报告；封批时随来源归档。视频、状态、动作和已生效粗阶段按同一来源时间选帧，清洗后的连续时钟只压缩被删时段；保留来源纳秒映射。两次有效动作之间即使仍为同一次人工接管，也不能让动作窗口跨越删除边界。BC/RECAP 均适用，不会修改原始 MCAP 或把未知评价补成成功。

20条历史A类同时保留未清洗回放（8772）和清洗后回放（8773），便于核对。清洗回放记录清洗前后时长及原包位置，三路视频同步移除相同的源时间区间；其历史标注缺项仍与正式训练验收分别显示。

## 分层核验（2026-12-02 更新）

不改变录制结束后的评价弹窗，也不改变普通清洗工作台已有的深度/触觉选择和缺失处理。

- **原包完整性**：MCAP CRC、索引、清单、消息计数及共享资产；通过仅表示这部分检查通过。
- **DAgger业务**：实际分类文件夹、控制归属、接管原因、任务定义、动作语义等。历史质量等级及结束评价不作准入依据；其他实质检查失败仍停止转换。
- **录制器合规**：使用开发者提供的新版 `recorder-conformance`。未提供报告显示“未核验”，不是“认证通过”。已有绑定报告按下述 DAgger 专用准入规则评估；报告变化或原包变化要求重新核验。当前内部DAgger链路仍允许没有外部认证报告的原包通过原有门禁转换，但会保留未核验提示，不能据此宣称符合通用发布规范。脚本认证结论也不代替人工审批登记。
- **成品契约**：当前为 `dagger_masked_30hz_v1`，保留30Hz、动作掩码/权重/窗口、BC和RECAP语义；并非 `native_indexed_v2`。通用发布包校验不能直接套用；命令遇到本工程DAgger单条或合并包会输出 `UNSUPPORTED_PROFILE`（退出2），而非误报通过。

开发者原包保存在 `tools/conformance/`，`provenance.json` 记录来源压缩包SHA256；上游脚本保持原样。本入口从完整仓库checkout运行（不是只含Python模块的wheel）；需满足各工具 `scripts/requirements.txt` 及系统FFmpeg依赖。

### 录制器验收并接入结果

由维护人按实际版本和场景填写 `tools/conformance/recorder-conformance/templates/` 中的认证目标与运行登记。不要把普通录制的业务结果、缺失的固件版本或审批内容编造为认证设置。报告和登记目录必须在原包外，输出目录须为新路径。

```bash
PYTHONPATH=src .venv/bin/python -m convest.dagger.conformance recorder \
  --target /path/to/actual-certification-target.yaml \
  --runs /path/to/actual-runs.yaml \
  --out /path/to/new-report-directory \
  --root /path/to/outputs/dagger-ui
```

按官方工具退出码保留 `0 certified / 1 rejected / 2 incomplete`。该命令用运行前后原包快照、报告SHA、目标和登记SHA绑定结果，在 `--root/conformance/episodes/<原包manifest的SHA>/` 登记，后续转换读取该处证据。不修改原包。不要手工把结果改成PASSED；`--root` 应与UI的 `DAGGER_UI_ROOT` 相同。历史批次不重跑、不重写成品；需复核时运行正式命令。

### 通用 LeRobot 发布包验收

仅在包真实实现相应契约时选择profile；新版原生异步格式仍是后续开发内容。

```bash
PYTHONPATH=src .venv/bin/python -m convest.dagger.conformance lerobot \
  /path/to/native-package --profile native_indexed_v2 \
  --archive /path/to/source-episode --report /path/to/new-report.json
```

新版规则：固件版本可省略/null，但不放宽机器人型号和标定信息；辅助相机CRF16/18不要求额外审批，与设备配置核对，CRF20仍要求完整审批字段；双臂双手多流原生统计按对应维度分块复算。可选字段、明确缺失和未知结果继续区分，不补造版本、审批或采样值。

独立导出CLI中的旧 `--format-report` 已移除，避免把普通完整性凭据当作认证报告；可用 `--integrity-report` 提供绑定当前原包的完整性证据，不提供时现场执行完整性检查。正式录制器认证仍通过上述独立入口执行。


## 本地5条试转换

主界面已移除旧20条历史报告入口（原文件留作历史证据）。本地试转换卡片读取 `outputs/dagger-ui/local-trial-report.json`，显示本次5条的BC/RECAP帧数和错误，不与普通自动工作流队列混用。测试配置在 `outputs/local-five-trial-20261202/spec.json`，三个上传开关均false，传输回调额外拒绝调用；数据仅从202下载只读副本。四路输出使用原包记录的配套状态统计和既有定位器；当前DAgger为58/58。测试通过表示本地转换、视频/数值/动作掩码及封批校验通过，不等于已交付服务器或native_indexed_v2全项认证。


## 最新规范完整复核（2026-12-03）

本地原包五条均执行新版录制器工具完整S1（不带--only），每条27项记录均pass，含所有整数深度帧解码与全部RGB解码；S2/S3/S4无实验样本，不列为通过。录制器身份来自episode自报，不能替代发布负责人审批。哈希单元布局的核验输入应将shared_dir指向devices_ref所在的实际哈希目录，并以共同_shared作为assets_root，以允许任务卡等兄弟单元；核验入口会按真实SHA校验后的引用补充缺省根目录，不复制或改写原包。

本地旧DAgger功能试转通过不代表通过最新版发布包标准。完整检查区分legacy和native_indexed_v2；当前原生流、来源媒体/行映射/分段索引及schema2协议尚未生成，30Hz落盘重采样、预生成interaction ROI也与规范的加载期策略有差异。不能通过补_SUCCESS或修改校验器宣称通过。应另开发原生发布profile，保留原生视频时刻与数值CDR流，构造行映射、分段、协议、原生样本统计及有效文件清单；30Hz采样与ROI移至加载期，DAgger掩码语义继续保留。

完整检查发现的局部实现缺陷已修正：timestamp保持真实Arrow float32并在自身verify中强制核对；标准stats/episodes_stats描述全部存储行，训练掩码统计另存dagger_masked_stats.json和dagger_episodes_stats.jsonl，load_training_stats优先读取后者且保留旧文件回退。原有动作、掩码和训练归一化数值不改变。完整复核及修复副本位于outputs/full-conformance-20261203，原5条及昨日成品不覆盖，未上传服务器。

### 新版原生格式与GUI接入

`convest.dagger.native` 新增独立试验导出器：保留八路标准 JointState
原始 CDR 与双时间戳，使用左臂 command 原生消息作为参考行；三路 RGB
保留原生帧率、拍摄时间和完整视频，640 及以下画幅直接 remux。异步
state/action 在训练 Parquet 中为 null，实际数据完整保存在 streams 中。
原包、已有 30Hz 成品和 GUI 默认路径均不覆盖。

`convest.dagger.native_loader.NativeLoader` 在内存中按原有设置生成 30Hz
state/action、BC/RECAP 掩码及动作 horizon，使用索引定位 IDR 后读取图像；
可传入现有 InteractionCropper 在加载时生成第四视图，并在加载时 letterbox。
它不会把缺省轮次、场景或时限改成必填，也不会伪造固件或批准记录。

示例（输出必须使用新的本地目录）：

```bash
PYTHONPATH=src .venv/bin/python -m convest.dagger.native /path/to/episode --out outputs/native-trial
```

这是未发布的原生试包：不生成 `_SUCCESS`、不上传、不删除源文件。
功能读取成功与最新版核验认证分别报告。现有核验器的 RGB 隐式读取在
PyAV 14 上使用了不同色彩矩阵；独立核验使用隔离的 PyAV 17，加载器显式
使用原包声明的 BT.709 矩阵，不能为消除误报重新编码原视频。

原版核验器对真实样本的相机序列号别名及分段边界最近邻存在兼容差异，
由 `convest.dagger.native_audit` 使用显式记录 diff 的临时副本修复；原版核验包
保留不变，报告明确标明兼容版本，不把修复版结果说成未修改上游通过。
相机 ID 绑定原有 serial_number；最近邻在同一源媒体完整帧表中搜索，
半周期/身份/PTS/IDR 检查保持，不能为过核验改原 devices.yaml 或增加丢行规则。
限定范围的编码实测证据与整体认证分开，操作见 `tools/conformance/COMPATIBILITY.md`。
正式原生发布、训练工程接入和 GUI 默认链路切换仍须分别验收。


2026-12-03 GUI现已提供“新规范 · 原生 LeRobot / 旧版30Hz”格式选择。
新建设置默认原生；旧settings/spec没有output_profile时按旧版解释，历史队列不改。
本机当前设置经用户本轮接入请求切换为原生，未启动真实作业。

新版逐条执行原包完整性检查、未修改的录制端S1完整检查、原生导出、
原版编码/颜色测量和带显式差异的兼容修复版整包检查。报告、原始核验器diff和
指纹随成品一同保留。所有检查通过才生成完成标记并原子发布本机成品；失败
保留原包和诊断目录，不封批/上传失败成品。不会新增采集轮次、场景、时限要求。

每条成品是native_bundle.json + dataset/ + audit/ + load_plan.json封装。
批次按A/B收集独立已核验成品，使用native_collection.json，路径为
新布局为采集日期/A或B/日期_原始起号_原始止号/episodes/序号（旧任务仍为native-indexed-v2/A或B/批次/episodes/序号），不套用旧30Hz合并器；BC/RECAP
共用原生数据，保留各自的加载视图。发送到202/28也使用该独立目录，重试复用
已核验成品，不重新转换。不会自动启动训练；旧训练读取器不会自动理解此格式。

NativeLoader支持直接打开该封装并应用保存的30Hz、清洗、Prompt、BC/RECAP
和四路选择；NativeCollectionLoader读取整批。四路在加载时配置现有因果
InteractionCropper；配套统计可随包携带，定位器部署在加载环境。缺少ROI运行
资源时原生存储仍可完成，四路加载明确提示资源缺失，不伪造第四路。查看原生
完整回放可用apply_roi=False，GUI也是原生回放。

GUI新增已核验样包预览入口，可切换5条录制的15路真实原生视频，并按原始
拍摄时间定位实际阶段。试验报告与旧30Hz记录分开展示。实际训练服务的代码
接入仍是独立工作，不把文件传到28等同于训练已经可自动启动。

核验环境使用outputs/dagger-ui/runtime/site-packages中的隔离PyAV17（或部署
环境已有新版PyAV）；DAGGER_AUDIT_SITE可覆盖其位置。该环境只供核验子进程，
不升级其他工作机服务的Python环境。

2026-12-03：新版原生GUI不再叠加旧DAgger业务验收或本地运动阈值提示；
验收由两个最新核验包负责（成品使用已说明的兼容修复版），不新增人工批准门槛。
移除低速比例、接管速度/加速度、旧动作作废记录、时限及轮次统计提醒。
历史报告原样保留，原生记录页面不再展示旧业务诊断warnings；官方核验结果仍独立展示。
旧版30Hz导出兼容原有合同，不作为新规范验收使用。

DAgger 分层训练输出（本机生成后交付）：

- 新建原生任务默认生成 normal，并按所选10/20/30Hz实际保存数值和视频；原生母本仍只交付202。
- normal保存清洗、对齐后完整有效过程，每次录制对应一条episode，包含两种用途的动作掩码、权重与边界。静止切口、相机断档及阶段/接管边界保留在逐帧标签与来源映射中，动作窗口不跨边界。
- 从已落盘normal提取BC/RECAP。只有至少一个身体部位参与对应监督的行才进入用途成品；无监督间隙从数值及视频中一起裁掉，独立片段重新编号和计时，保留normal片段/行及原始纳秒时间映射。
- BC保留部位掩码，RECAP的剩余有效步数按原录制跨片段重算；动作窗口在新片段末尾截断。无对应有效片段时记录明确的0段成品，不捏造样本。
- 28分别使用可编辑normal/BC/RECAP根目录，其后按新布局接采集日期/类别/来源范围包名，BC接采集日期/原因码/来源范围包名，不自动增加Hz层级，不生成speedup。切换频率时由用户选择目标目录，来源或频率不同的已有成品不覆盖。
- 旧settings/spec缺少materialize_training时保持原生直传历史合同；保存启用新的分层开关后使用新链路。母本核验与训练派生验收分别记录，派生成品不宣称为原生格式认证。
- 原包、原生成品和训练成品按各自持久化凭据校验；关闭任一上传目标的本机测试保留所有成品。两目的地全部交付并回读核对后才释放本机大载荷。

两种用途都不勾选时，新分层模式仅生成normal。已有normal可独立提取用途，无需再次读取MCAP或原生母本：
`python -m convest.dagger.training /path/to/normal --from-normal --out /path/to/derived --purposes BC RECAP`。
GUI当前以原生录制自动处理为入口，用途在开始前选择；已有normal的独立补提取可用上述命令。

### 当前原因封包规则（reason-recap-v2）

本节覆盖早期“RECAP只存有效片段”的描述：RECAP现为完整normal副本，保留所有行和全部视频；动作监督有效性由掩码表达。BC独立按原因与接管次数封包，不与原始录制累计条数混用。

- F01_early/F02_retry/F03_roll：处理端指定BC纠偏目标harvest；原始任务索引和Prompt保留溯源，不改母本。
- F04_other：不训练，仅保留标签；FO4_other仅作拼写兼容，原字符串保留。旧原因不自动映射成新原因。
- `dagger.feedback`为N×4的-1/0/+1任务反馈，0表示未标注，须同时读取`dagger.feedback_known`；它不是advantage。F04不强制正信号，其前方也不强制负信号。
- `dagger.intervention_id/reason_id/ownership/control_state`保留接管与部位控制归属；`recap.value_mask`禁用F04和未知结果，`recap.advantage_ready`在尚无critic时始终false。
- `recap.trajectory_index`按源录制跨物理段连续；`recap.is_terminal`每条源录制仅最后一行true；`dagger.steps_to_end`按完整清洗后轨迹计算，不因换物理文件或subtask归零。
- `recap.reward_type`仅声明普通步/成功终点/失败终点/未知结果。失败代价与任务归一化尺度须训练时显式提供，不重新引入采集时限字段。价值模型与VLA训练部署不在此导出程序中自动启动。

BC队列持久保存在工作流状态中，各原因独立等待、封包和重试，已确认交付不重复上传。未交付BC的相关本机母批次暂不自动释放；原始数据和任何服务器文件均不因新规则自动重跑或删除。

新版DAgger清洗包含可确认的录制首尾静止，仍使用共享检测器0.1秒/1e-4rad/连续帧阈值，缺失或不完整窗口不用于判定。普通转换与旧任务默认保留首尾的行为不变。
BC独立封包的交付与母批次完成回读验证后，清理也覆盖独立BC包及已全部交付的原因暂存片段；未达到阈值或未交付的原因队列继续保留。改变BC封包条数仅影响后续封包，不切走已有待封片段队列。

BC按原因跨A/B累计，不额外按质量组拆散计数；每条片段仍保留来源质量组与录制UID。normal和RECAP继续按原类别/母批次保存。

### 各类别处理设置

202栏的可折叠表格按A/B/C/D分别保存`group_policies`（上传原包、转换、删除本机原包）。上传仅控制原始MCAP及必要共享资产；转换可独立于原包上传，完整转换结果归档202，28交付由右栏开关控制。C转换禁用，D可启用并使用相同转换链路与封批规则。关闭所有转换仍可归档，直接选择类别目录亦可。BC原因队列跨所有启用转换的类别累计，来源等级保留。

未上传不能勾选删除；删除只释放原始录制包。转换开启时须结果安全封入本地批次、转换无错误，或明确排除，且202原包及共享资产备份重核通过；未转换类别在录制结束、稳定及备份核验后释放。转换等待/失败、源文件或共享资产变化继续保留。成品清理独立，关闭原包删除不会删除原包。旧设置缺少策略时沿用旧开关及AB转换/CD归档语义；旧任务不会被新表格重新解释，主动保存才启用新策略任务身份。两个旧统一上传开关已由表格替代；历史布尔字段仅作恢复兼容。

ROI 裁剪方式在界面显示为“右手持串与番茄区域”。`in_hand119_right_truss_v1` 与 `old100_r11` 是历史模型配置标识，不是裁剪尺寸；内部标识继续用于成品溯源。常用界面只提供当前方案，已保存的旧版任务显示“双手交互区域（旧版兼容）”，保留其原有裁剪算法，不自动迁移。


### 图像路数与可编辑训练指令

三路图像隐藏高级设置中的整个 ROI 区域（定位器、状态统计、Python 环境、裁剪方式和设备）；切回四路重新显示，已填配置保留。开始跟随排除与接管前策略区间仍显示并生效。

“训练 Prompt”选择文本的来源，点击“编辑训练指令”可修改整任务以及 pickup／harvest／adjust／return 四个粗阶段文本，点击“应用”后再“保存设置”，无需每条录制重复填写。文本可为中文或英文。按粗阶段模式逐段选择对应文本；整任务模式统一使用任务指令；“沿用采集时的指令”直接读取控制记录中的 `prompt`，编辑模板不替换这项来源。BC F01／F02／F03 纠偏仍指定 harvest subtask，其训练文本使用编辑器中的“采摘／纠偏”指令；F04处理保持原有约定。

`prompt_templates` 随任务配置及原生成品加载计划保存，生成normal时保留到来源上下文，独立BC封包时沿用该来源的纠偏指令。旧配置缺少此项时使用原模板；不回写原MCAP，不改变接管原因、原始阶段与原始Prompt。

采集端核对依据：`franka3-sharpa-pi05` 的 `franka-sharpa-dagger` 分支中，`deploy/fr3_sharpa_control/operator_review.py` 管理任务结果及 F01～F04原因；`deploy/fr3_sharpa_runtime/dagger.py` 在控制帧写入 `stage` 和 `prompt`；`dagger_execution.py` 将实际模型指令传给执行与录制。因此评价原因与原录制指令是两种独立信息。

“训练指令设置（可选）”中以并排的“任务预设”和“编辑训练指令”按钮提供入口；点“任务预设”后在小弹窗中选择“番茄采摘”或自己的模板，再点“使用此预设”。编辑训练指令后填写预设名称并点击“保存为预设”，再点击主界面“保存设置”，即可持久保留并一键切换。同名预设会更新；内置预设不覆盖。“应用”只修改当前指令，命名预设保持原样。预设仅保存整任务和四类阶段文本，不修改图像、服务器、训练频率或原始标记；沿用采集时指令模式继续使用原记录。配置字段 `prompt_presets` 保存个人命名模板，加入预设库本身不改变转换身份，真正选用的 `prompt_templates` 才影响转换结果。

新任务默认“沿用采集时的指令”，页面常驻说明自动从录制包读取、无需填写。指令来源、任务预设和编辑入口收进默认折叠的“训练指令设置（可选）”；旧任务继续使用原来保存的来源。BC原因纠偏目标规则不变。已生成的normal／RECAP和按原因提取的BC在批次结果中提供“实际训练指令”折叠明细，文本读取已完成成品的episodes记录，保存来源和实际使用的指令；不根据当前界面配置反推历史结果，旧批次未登记则不展示该明细。


### 接管原因与训练标注（当前规则）

采集控制记录中的 `stage`／`prompt` 可能来自V-JEPA判断，始终作为未独立复核的原始记录保留。处理端训练标签不与它们画等号：

- `recorded`：沿用当时模型收到的文本，不宣称阶段正确。
- `reason`：按 `reason_stage_map` 将操作员标记的接管原因映射到目标阶段，再取该阶段的训练文本；没有映射的区间使用整任务指令，目标阶段标为未知。
- `goal`：全程及BC片段只用整任务文本；不要求原包存在阶段或Prompt，不生成虚假的阶段标签。
- `stage`：历史“采集阶段→模板”模式，保持旧加载计划兼容，不作为新的已确认阶段标注。

“编辑训练指令与原因标注”中可调整F01／F02／F03的目标，默认仍为harvest；可选pickup／adjust／return或不训练，也可增加与采集记录一致的新原因码。F04仍只保留记录、不训练。BC按每条来源自己的映射和文本导出，不再固定harvest；RECAP保留完整轨迹，在reason模式下沿用normal的处理端目标标签。原因被设为不训练时，不生成该原因的专家正信号及接管前负反馈。映射与指令作为不可变加载计划和normal来源上下文保存，命名预设的 `reason_presets` 同步保存对应映射。旧预设缺少映射时使用默认原因表。

成品新增数值列 `dagger.training_stage_id`（0未知／1harvest／2pickup／3adjust／4return）、`dagger.training_stage_known`（是否存在已配置的操作员原因目标，不代表独立验证了画面语义）以及 `dagger.prompt_source`（0采集未复核／1原因映射／2整任务／3历史采集阶段模板）。原记录仍在来源上下文中。`coarse_stage_index=0`表示没有可用的训练阶段索引；采集原指令模式中已有的记录段索引仅作未复核来源回查。

本轮不改变原包和成品规范核验、不增加采集填写要求，不训练critic，也不改原包备份或删除条件。既有封存数据不重写。

### 当前界面仅保留两种指令来源

日常选项仅“按接管原因标注（默认）”和“整任务指令（无需阶段标注）”。GUI不再显示stage历史模式或recorded采集原指令模式；旧settings使用这两项时，编辑界面按reason默认模式加载，点击保存后用于后续新处理。磁盘旧settings不会仅因打开界面被改写，历史spec/load_plan和封存成品仍按原模式由底层兼容读取，不重写旧数据。


### BC 完整接管样本与封包

运维需要等待整批新版全部交付后再清理时，可在绑定原任务 spec SHA256 的 `cleanup-policy.json` 中设置 `defer_cleanup: true`。该开关同时暂缓本机原包副本与批次载荷的释放，上传、校验和转换继续进行；外部交付验收通过后解除暂缓，仍须通过原有逐项回读、内容一致性和持久化清理凭据检查。开关不修改任务规格或队列；非布尔值视为无效策略并保留本机数据。

一次接管（来源 episode UID + intervention_id）对应一条 BC LeRobot episode。normal 的物理子段、静止裁剪与控制边界不会增加 BC episode 数；只合并同一次接管已有的有效人工纠正行，不恢复清洗删除的数据、不补帧。原始时间、粗阶段、任务索引及每段 normal 行映射保存在 processing/episode_*.json 的 bc_source_segments 等字段。各内部边界仍截断 dagger.max_horizon，禁止动作窗口跨静止切口、断档或控制边界。normal 按来源录制合成一条完整 episode，RECAP 保留该完整轨迹与逐帧反馈。

early、retry、roll 按采集日期分别累计，默认每 20 次完整接管封为一个 LeRobot 包（即 20 条 BC episode），不足 20 次在收尾时封包。旧待封队列的多个碎段按同一 correction_uid 合为一条，队列键和计数不变；已封存/上传的包保持原样，不自动重写。


### 完整 normal / RECAP episode

训练 normal 按 source_episode_uid 归并：一次原始录制清洗、对齐后的全部有效行存成一条 LeRobot episode，阶段、执行代次与接管变化不再增加 episode 数。来源原生子段及其行映射保存在 normal_source_segments；dagger.normal_segment_id 标明内部连续区间，bc/recap.max_horizon 仍在各区间内截断。原始纳秒时间严格递增，视频与数值逐帧对应，不插值、不补回删除或无效行。RECAP 保留 normal 的全部行、视频与来源录制边界，一次录制只有一个终止标记；BC 从 normal 提取每次接管，按原因归类，同一次接管即使跨内部连续区间也只生成一条 BC episode。已发布旧包保持原样，新规则仅用于更新后新生成的数据。

### 视频存储分辨率

DAgger normal 与普通遥操导出一致：head、wrist_left、wrist_right 保留原生母本的图像分辨率，不在视频存储阶段统一缩放或补边；interaction 仍由原 ROI 裁剪器输出 224×224。BC 从 normal 提取，RECAP 保留 normal 视频，二者继承同样的尺寸。模型输入缩放仍可在读取阶段通过 NativeLoader 的 preprocess 参数执行，不影响存储格式。

已有完整 normal 可使用 `python -m convest.dagger.training 母本 --out 新目录 --fps 30 --layout reason-recap-v2 --reuse-normal 旧normal目录 --purposes BC RECAP` 修复视频尺寸。该方式验证母本绑定和逐帧来源后，仅恢复三路原图视频；数值表、动作掩码、时间与来源映射逐字节复用，interaction 视频原样复制，不重复运行原始核验、清洗、对齐或 ROI。旧的缩放 normal 不会被新规则当成已完成缓存复用。

## DAgger 分类与转换准入（2026-12-07）

此规则仅用于 `/dagger`：以原包实际所在的 A/B/C/D 文件夹为准，不用 `quality.grade`、`review_ready`、`execution.outcome`、`recording_error` 或结束标签重判类别。各类别是否上传、转换仍遵循已有策略；默认 A/B 转换，C/D 不转换，已有 D 类可配置转换能力保留。未分类的 pending 不进入转换。

`manifest.status`、`collection_state` 的 finalized/failures、`task_result`、`end_reason` 缺失、非正常或历史不一致，不再单独拦截 DAgger 转换。仍须等待文件快照稳定，检查 UID、有效起止时间、无未完成临时文件、MCAP CRC/索引/消息计数、载荷清单/SHA、共享资产、必要数据流、视频解码和成品契约。转换期间源文件改变仍停止该条。

原始 JSON、MCAP 和录制器核验报告不改写。完整录制器报告仅允许跳过 ST-002 中的结果/结束字段和 ST-003 状态标签不符；ST-002 其余必填字段、recorder 身份及共享引用仍逐项检查，其他失败、无法判定或部分运行仍阻断。另存 `dagger-admission.json`，绑定原报告 SHA、原始元数据摘要及实际分类；核验成品时重新检查该证据。原始报告若 rejected，界面显示“未认证；DAgger准入通过”，不冒充 recorder 认证通过。普通转换和原始上游认证脚本保持严格规则。

缺失或未知的任务结果原样保留，RECAP 的 `result_known` 和 `value_mask` 为 false，不编造成功或失败；BC 仍按真实接管及原因产生。正常输出的纠正来源类别保存为实际文件夹，同时保留原始质量元数据。旧成品不会被自动重新解释或迁移；代码更新本身不启动转换、移动数据或删除数据。

## 历史录制的本地归并任务

当前本地下载消费流程显式使用 `admission_profile=rgb_joint_v1`：训练必需输入为 RGB、关节状态/动作与控制记录，深度仅保留在原包中，不写入训练视频列。原录制器深度专项 DP-001/002/003 结果（包括失败或未核实）原样保存在 `optional_modalities.depth.checks`，缺失深度的引用为 `missing_streams` 中的 null；不把深度认定为合格，也不据此阻断已独立验收的 RGB 训练。通用容器完整性、RGB、关节、时间与控制检查不豁免。旧 `historical_rgb_joint_v1` 和 `recorder_complete_v1` 规则保持不变，旧母本按自身验收凭据复用；原每日队列、原冻结 spec 和既有成品不重建。

`python -m convest.dagger.local_campaign` 使用逐UID计划，先 `--mode pilot --pilot-uid UID` 验证真实小批，再以同一 `--root` 执行 `--mode remaining --accepted-state 原交付state.json`。小批交付及原包归档验收标记绑定当前代码recipe；未通过不能启动剩余数据。已有18条UID直接复用其原交付凭据，不进入下载转换；C/D独立归档和BC筛选，不进入完整full/RECAP。

用户授权的第一批历史录制可显式使用 `admission_profile=historical_rgb_joint_v1`：仅接纳没有消息的历史深度、触觉及辅助dispatch日志通道。三路RGB、四组关节状态/命令（58维）、控制归属/上下文仍必需；非空但损坏的深度负载、缺少模型必需输入及其他检查失败仍拦截。默认配置仍为 `recorder_complete_v1`，普通转换不受影响。完整录制器原始rejected报告保留，专用准入通过不等于完整录制器认证通过。

转换在工作机本地运行。202仅执行一次性SSH文件校验/归档事务，不安装转换程序或依赖；28接收经校验的full/BC/RECAP。归档先校验原始全部载荷，再统一共享资产引用、重建manifest/checksums，原元数据保存在 `_reports/migrations/UID/`；MCAP字节不变。正式副本回读通过且对应训练交付再校验通过，才移除history原包及同UID旧副本。C/D需正式归档通过并保存独立筛选报告才移除history源位置。

BC筛选报告仅列候选，不能当已导出的训练样本：F04、旧原因码、测试回合、无实测人工控制、开放尾段或太短片段不纳入候选。损坏容器保留在正式原始归档中待专门修复，不通过跳过CRC来生成BC。

已交付记录及时释放本地下载副本和临时数据；JSON审计、原元数据和上传凭据保留。全部173条均有已校验的正式归档且旧生产录制已退场后，才撤销history目录。其余合成验收样例/未归类上传残余保持相对布局，单独归到 `_legacy_review`，不进入训练，也不删除未知数据。

归并事务只对已核对的同一MCAP物理硬链接复用当前阶段的读取结果；发布前源文件、删除前正式副本仍执行新的完整SHA计算，独立副本不跳过读取，不使用跨事务的mtime哈希缓存。引用资产允许分批补齐缺失文件；同名不同内容拒绝覆盖，当前声明的文件/子目录仍精确校验。原始清单SHA也绑定计划，原样暂存副本可校验后续接。

历史RGB/关节准入还允许缺少不参与训练输入的color CameraInfo消息，以及已知旧版补充日志 `/dagger/frame`、`/teleop/arm_commands`、`/teleop/validated_arm_commands` 未列入设备声明；校准资产、实际RGB码流/硬件、58维状态动作和控制归属仍核验。未知未声明话题不自动接纳。

训练图像的每个有序读取片段从首个有效目标的索引前置关键帧开始解码，避免清洗切段后反复解码整段视频前缀。目标PTS、最近帧/新鲜度判定、RGB颜色转换、因果ROI调用顺序及编码参数保持一致；空片段或全部缺失的片段不启动解码，目标PTS不匹配仍报错。

本地归并CLI复用 `outputs/gui/settings.json` 的传统训练交付策略：OSS模式下full、BC、RECAP调用同一OSS上传/最终发布/中转清理模块；202原始归档仍走原SSH文件事务。传输策略独立于冻结转换配置，保留原队列、包名、清单和交付身份，已完成交付不重传。最终凭据回读和本地删除前校验继续生效。

仅在OSS准备阶段确认中转挂载不可用时，记录 `transfer_fallbacks` 并回退到原直传，避免整条队列因中转断开停滞。上传中断、哈希不一致、发布或删除失败均不走此回退；后续包仍优先尝试OSS，挂载恢复后自动使用。

同一最终存储有健康SSH入口时，CLI读取任务根的 `oss-relay.json`，也可通过 `--oss-relay-config 文件.json` 指定OSS备用入口（`server`和相同的`final_root`），重启后保留该策略。指定健康入口后，训练成品的OSS上传和最终存储回读均走该入口，避免继续访问已故障的连接；目标目录、清单和凭据身份保持不变，记录`transfer_relays`。准备阶段的挂载或连接不可用允许一次重试后回退直传；上传中或校验失败不被隐藏。
