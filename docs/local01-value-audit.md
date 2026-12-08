# Local01 与完整 Episode Value 数据审查（2026-12-08）

当前数据处理冻结基准为 **31f5bee**，对应独立索引 **v1-20261208**。后续终止审查代码已撤销，128 条终止字段的历史审查状态不再作为数据端待办，140 条人工审核成功结果保持不变。已有 v2 导出与[终止复核报告](terminal-review-20261208.md)仅保留历史记录，不作为本轮选定基准。后续 Reward、Return、Value Model、Advantage 全部转入 tomato-openpi 的 franka-sharpa-recap，数据端不再扩展。

本次已完成实际代码审查、独立索引生成与数据接口验收。未启动训练、未做算法对比、未确定奖励权重。原始 MCAP、normal/full、BC、RECAP 不改写；没有复制视频。训练工程 `/home/user/tomato-openpi` 的 `franka-sharpa-recap` 未改动。

## 工程与交付位置

本批数据实际生产代码位于 `/home/user/dagger-convert-ui`，基于 `main` 的 `e577b3d`。历史 `/home/user/convert_data_job-worker` 是另一个已有 checkout，当前不包含本批 DAgger 实现，本次没有在那里切分支或创建新 checkout。

新增代码独立放在 `src/convest/local01/`，不修改现有 `convest.dagger`。原因是现有 `dagger.common.recipe()` 会对 dagger 下 Python 源码计算生产指纹；新增审查模块不应使历史转换凭据失效。28 上仅上传隔离的代码 ZIP 和新视图，不改服务器生产源码或依赖。

28 服务器交付：

```text
/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/local01/v1-20261208/
  meta/{info,protocol,event_statistics,code_identity}.json
  events/{intervention_index.parquet,unresolved_events.json}
  samples/{local01_labels.parquet,local01_candidates.parquet}
  value/{episode_value_index.parquet,episodes.json,coverage.json,
         unresolved_data.json,reward_configuration.json}
  lineage/{source_mapping,source_snapshot}.json
  manifest.json
  _SUCCESS
```

本机生成与验收材料：`outputs/local01-20261208/`。其中 `reports/acceptance.json` 是实际服务器读取验收，不是模型效果评价。完整未确定事件和 Episode UID 见服务器的两个 `unresolved` 文件及本机取回的报告。

## 十项代码核查

| 核查项 | 代码与结论 |
|---|---|
| RECAP 结构 | `dagger/native_loader.py`、`training.py`、`recording.py`。本批 29 包、140 个 A/B UID、626,481 帧，normal/full 与 RECAP 保留完整清洗后轨迹；BC 是按接管导出的片段。58D state/action、30Hz、四路图像、控制字段、监督掩码与来源 provenance 可关联。 |
| intervention_id | `metadata.intervention_ids`、`validation.pair_interventions` 检查源事件 ID，不重新发明 ID。跨 Episode 必须用 `(episode_uid, intervention_id)`，不能仅用整数 ID。索引保留缺失、重复、不完整结束诊断。 |
| ownership | `validation.control_records` 从 ownership topic 的 `publish_time` 读时钟，四部位枚举 0=hold、1=policy、2=human。按源时钟因果 ZOH 映射；超过实际 loader 的 50ms 有效期或与导出字段不符，标为不可靠。 |
| human_start/end | 录制端实际代码见 `/home/user/sharpa-pi05/deploy/fr3_sharpa_runtime/dagger.py`、`fr3_sharpa_control/mcap_capture.py`。start 是请求接管并进入保持，不代表已开始人工动作；选侧跟随后才实际产生 human ownership。end 是恢复新策略控制，不等同于人工停止跟随，二者之间可有 hold。事件软件源时间不是硬件确认时间。 |
| sides | 当前录制端 takeover 会声明两侧，实际 follow 可以只选一侧。历史 158 次缺失、224 次声明范围宽于实际，原记录不补写。当前录制端源码不能证明所有历史缺失事件均由同一版本产生。新索引用事件内实际 ownership、人控 mode、事件 ID 和时间重建部位；无可靠人控证据的部位为 Unknown。 |
| feedback/mask/horizon | `purpose_rules.signals` 原正反馈依据 human+认可原因，原负反馈依赖 start.sides；它不是最终有效 Action 筛选。`segments.classify/horizon_lengths` 与 native loader 生成 mask 和各部位 horizon。新索引同时使用有效动作映射、完整部位 mask、已有 horizon、原因和观测对齐。原 feedback=0 不能解释为负反馈。 |
| 前后动作映射 | 新 `events.analyse` 用原始 int64 ns 关联；负候选限于同事件实际接管部位、之前连续 POLICY 段。窗口参数读冻结 provenance/load_plan，本批 393 次都明确为 1.0s，并非新拍定。人工正候选沿用原 0.3s follow 起始裁剪、有效 BC mask/horizon。输出每部位 command topic、原生 sample_index、capture timestamp。 |
| 身体通道 | `dagger.protocol.GROUPS`：左臂 `[0,7)`、左手 `[7,29)`、右臂 `[29,36)`、右手 `[36,58)`。实际 140 条 state/action 名称与 canonical 58 名称逐一核验，未套用 116D 适配器。 |
| 清洗/重采样 | 保持既有双臂 100ms/1e-4 静止规则；清洗不按接管控制权决定，可能删掉等待段。TimeMap 将紧凑 30Hz 存储时钟映回原始 ns；数值因果 ZOH，不做关节时间插值。RGB 是半周期内最近帧，可能稍晚于动作时间；新局部标签排除跨控制 epoch 的图像，交互图像不得用未来帧。horizon 在原始缺口、清洗段、控制权、事件、阶段、标签变化时截止。 |
| MCAP 追溯 | `processing/sources/*.json`、每条 processing provenance、native `source_lineage/platform_index/platform_manifest`、正式原包 manifest 连通 UID、MCAP volume SHA、native fingerprint、流内 sample_index、图像 capture/index。`parent_rows` 是重采样 native 子轨迹行号，不是全局 MCAP message index。catalog 对正式原包 UID/MCAP SHA/大小和 native 流 SHA 绑定；沿用既有原包完整性凭据，不重新全扫 MCAP。 |

## Local01 生成规则与实际结果

标签是基于控制行为的弱候选，不是人工逐帧证明的错误或真实 critic advantage。认可原因沿用既有规则；F04_other 不自动赋予局部正负标签。

- Positive=1：实际人工控制、对应事件及认可原因、有效 Action/mask/horizon、可靠时间和图像对齐；hold、切换段和无效动作排除。
- Negative=0：同事件实际接管的对应部位，接管前连续策略执行与冻结窗口相交，再筛选有效 Action/mask/horizon 和可靠映射。
- Unknown：`local01_condition=null`、`local01_known=false`。绝不把原 feedback=0 转成 Negative。
- 每个 candidate 只监督所选身体部位，提供 58D action_mask 和 50 步 horizon_mask。整个 chunk 不跨标签、事件、ownership、清洗或阶段边界。

| 项目 | 本次实测 |
|---|---:|
| A/B 完整轨迹 / 帧 | 140 / 626,481 |
| 接管事件 / 实际观察到人工控制 | 393 / 371 |
| 认可原因事件 | 338 |
| 有效 Positive / Negative 候选事件 | 336 / 336 |
| 同部位正负成对事件 | 336 |
| 成对候选覆盖轨迹 | 118 |
| Positive / Negative 去重时间步 | 130,210 / 9,928 |
| Positive / Negative 部位样本 | 260,420 / 20,274 |
| Unknown 部位×时间步 | 2,225,230 |
| 没有接管的完整轨迹 | 15 |

| 部位 | Positive | Negative | Unknown |
|---|---:|---:|---:|
| 左臂 | 125,988 | 9,868 | 490,625 |
| 左手 | 125,988 | 9,868 | 490,625 |
| 右臂 | 4,222 | 269 | 621,990 |
| 右手 | 4,222 | 269 | 621,990 |

393 事件均入索引。诊断可以重叠：缺少/重复 end 18；不完整结束标记 4；无人控 ownership 22；原因不认可/缺失 55；无有效正候选 57、无有效负候选 57。原始缺 sides 158、范围宽 224 均保留审计记录。负样本增加主要来自摆脱缺失 sides 的限制，不能理解为新发现了同等数量人工确认错误。原始帧数仍不均衡，本次不进行采样策略或模型效果对比。

早期 308/182/180 等数字是旧结果与旧规则统计基准；6 条任务结果在此前已实际补齐，之后既有规则统计为 336/210/208；本次再加实际部位重建和边界筛选，不能拿不同规则数字作为训练效果提升。

## 完整 Episode Reward / Return 审查

已建立全量逐步索引：UID、timestep、source ns/frame、observation/state/action 引用、task prompt、粗阶段、ownership、intervention、原 RECAP reward_type/is_terminal、奖励证据组成、终止/截断状态、来源映射。

**覆盖完整清洗后 Episode 不等于原始物理时间无缺口。** 30Hz 输出连续，原始时间因静止清洗可能跳跃。每步保留源时间差和清洗时间差，以及 `source_time_gap_after`；没有把删除区间当成零耗时，也没有将缺口直接判为 terminal。若未来奖励需要未保留的原始逐帧内容，应按索引回读 native/MCAP，不能从现有稀疏行臆造。独立任务完成时延也没有逐条标注；录制时长、保留源时间跨度、清洗后时长分别保留。

| Reward 证据 | 覆盖及语义 |
|---|---|
| 完整任务结果 | 140/140 已复核 success；原字段 unknown/failure 仍作为来源记录。这不等于录制结束机制也已确认。当前批没有已复核失败样本。 |
| 时间 | 140/140 有记录时长与逐步时序，不能混称精确自主任务完成时长。 |
| 接管 | 全部 393 个事件保留；393 个均可关联前序 POLICY 的导出时间步及 native 时间/阶段；四部位关联另存，未实际跟随的请求也单独保留。 |
| 局部操作结果 | 0/140 有独立确认的逐操作 success/failure 字段。Local01 不能代替这类真值。 |
| 既有质量反馈 | 组别、接管原因、执行/录制 incident、局部反馈、已有 RECAP reward_type 等保留来源，不自行合成为奖励。 |
| 数值逐步奖励 / Return / 201-bin | 均为 0 条已生成；scalar_reward、return_target 均为 null。既有 RECAP reward_type 是类别证据，不能直接当成已确认标量。 |

接管成本不施加在人类纠偏动作上。索引分别保留请求切换、实际人工开始/释放、策略恢复，以及接管前连续 POLICY 的时间步和阶段。成本值和归属方式为独立待配置项；不把接管计为 Episode terminal。F04 或没有实际 follow 的请求保留奖励审计线索，但是否计成本以后明确配置。

### 结束机制与 Bootstrap

| 状态 | Episode 数 | 末行 terminal / truncated |
|---|---:|---|
| 明确 completed 且复核成功 | 12 | true / false |
| operator stop，任务终点未确认 | 102 | null / null |
| 录制或执行故障 | 14 | null / true |
| 旧 invalid 结束需审阅 | 5 | null / null |
| 结束机制不明 | 7 | null / null |

以上 140 条任务结果仍为 success；系统异常不改判为策略失败。128 条终止语义不充分列出 UID 和原结束证据。故障可以证明录制截断，但不能证明任务此前尚未完成，故不能直接强制 Bootstrap。接口支持明确 timeout 且已知 nonterminal 时 `is_terminal=false,is_truncated=true,bootstrap_required=true`，本批没有这类已确认案例。其他非结束行不是 terminal；接管与清洗缺口都不是 terminal。原 RECAP 最后帧 terminal 另列保存，避免混同来源标签与真实终止证据。

动作来源映射 626,481/626,481 行可靠；控制权映射四部位全部可靠 626,477 行，4 行不足；观测与事件四部位全部对齐 624,409 行，2,072 行未全部通过。逐行 known/对齐字段及待确认 UID 清单保留，不能把全量索引覆盖率当成全部训练样本可用率。

### Value 输入与尚待配置项

`read_value_step` 提供图像引用、58D 记录状态、任务 Prompt、粗阶段及 Return 字段。Action 引用只用于审计，不进入这个 Value 读取接口。最终模型是否采用完整 58D 状态、如何编码，以后续选定实现规范为准，此处没有替模型确定输入结构。

`reward_configuration.json` 中成功/失败/耗时权重、takeover_cost、归属规则、discount、Return 归一化、bin_edges 均未设置。201 仅记作后续请求的 bin 数，不生成标签、不固定范围。统一奖励和真实终止/截断语义确认后，训练模块才能计算原始标量 Return，并再映射 bins；目前不能宣称完整 Value 训练 target 已就绪。

## 读取与验收

在已具备 numpy/pyarrow 的环境，用仓库 `src` 或隔离 ZIP 加入 PYTHONPATH：

```bash
python -m convest.local01 check --view VIEW
python -m convest.local01 sample --view VIEW --index 0
python -m convest.local01 value-sample --view VIEW --index 0
```

新批次使用 `python -m convest.local01.catalog --help` 生成新 catalog，再使用 `python -m convest.local01 build --source-root FULL --catalog CATALOG.gz --output NEW`；已有输出拒绝覆盖，目录不能放在输入树内。必须用对应新批次的原生来源和实际冻结参数，不能拿旧 catalog 混用。

验收：8 项契约测试通过；28 上新视图全部 manifest SHA、4 张核心 Parquet 覆盖数通过；四部位×正负 8 种实际样本读取通过，50×58 mask 后动作有效；首末 Value 输入不含 Action、Return 均 null；全表标量 reward/Return 都为 null；140 条 state/action 名称核验通过；源 full 树前后 inode/size/mtime/ctime 快照完全一致，读取的元数据/数值与源 SHA 一致；新增视频为 0。BC/RECAP/MCAP 未执行写入操作，视频沿用已认证源引用，没有重新解码或转换。未做模型训练或算法对照实验。
