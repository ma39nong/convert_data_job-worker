# 成功 Episode 的终止证据复核（2026-12-08）

**历史记录，已停止采用：** 用户最新指定以 `31f5bee` / `v1-20261208` 为数据处理冻结基准。本报告及已导出的 v2 仅保留历史，不再作为当前默认版本；相关终止审查代码和测试已撤销。下文原“冻结决定”及 130/10 分类是当时记录，不再驱动数据端补审。140 条人工审核任务成功不变；后续 Reward、Return、Value Model、Advantage 移交 tomato-openpi 的 franka-sharpa-recap。未删除或覆盖任何已导出数据。

**冻结决定：** 根据用户本轮最终指令，本次索引补充后即冻结 `v2-terminal-20261208`，不再寻找 completed/成功事件，不再追查精确成功时间。140 条人工审核成功是任务结果依据；正常收尾轨迹用有效末行作为后续 Return 的近似终点并记录来源。录制异常和旧数据末端证据不足的标记保留，交后续训练端处理。下文“缺少证据”是冻结时的事实清单，不是待继续执行的采集或审查任务。

## 结论与对上轮口径的修正

140 条任务成功仍全部确认。上轮 128 条“终止待确认”是实现过于依赖原 `end_reason=completed`，把缺少精确成功时间、执行进程报错和采集数据截断混在了一起；不是这 128 条任务尚未成功。

进一步核对 202 正式原包 `episode.json/events.jsonl/metadata.yaml/channel_stats.json` 及其 manifest SHA，结合 28 full 来源控制事件、所有导出行原始时钟、录制关闭记录后，**新增确认 118 条，加上原 12 条，共 130 条可确定清洗后成功 Episode 的终止边界；10 条仍需确认成功终态与录制末端的映射**。140 条任务结果均保持 success，未将剩余 10 条改判失败。

采用的边界语义：已复核成功、录制有关闭证据、无已记录的采集失败，允许把清洗后末个保留帧作为 Episode 结束代理；**不把它宣称为最早成功发生的物理时间点**。这一口径是对完整清洗轨迹的终点表示，未新增奖励配置、终止检测模型或训练。

| 本次分类 | 数量 | 处理 |
|---|---:|---|
| 原本明确 completed 的成功轨迹 | 12 | 保持成功终止 |
| 通用 operator stop，但复核成功且正常录制关闭 | 102 | 补为成功终止 |
| 旧 invalid，但最新成功复核且录制关闭 | 5 | 保留旧原文，独立索引补为成功终止 |
| 旧 end_reason 缺失，但成功复核且录制关闭 | 5 | 补为成功终止，不编造原始结束事件 |
| 执行/清理失败，但未出现录制采集失败，关闭证据存在 | 6 | 保留执行 incident，补为成功终止 |
| 明确采集失败 | 8 | success 保持；末端 terminal=null、truncated=true |
| 历史迁移缺少原始关闭凭据 | 2 | success 保持；末端 terminal/truncated 均 null |

130 条末行 `is_terminal=true,is_truncated=false,bootstrap_required=false`。8 条采集失败不能确定成功状态是否进入现有尾部，不能仅凭 capture truncation 强制价值 Bootstrap。2 条历史迁移停止机制未知。所有非末行保持原继续语义；接管及清洗边界未改成 terminal。

## 核查到的原始证据

- 原包均有 `start_time_ns/end_time_ns`，140 条 full 导出时钟全部在源 Episode 范围内，UID 和源起止时间一致。读取的原 episode、events、metadata、channel stats 均对照正式 manifest SHA；再次使用时对照 full context SHA 与数值来源 manifest，并逐列核验原始时间序列。
- 控制上下文中实际事件类型包含接管/跟随/恢复/阶段切换、gateway_status 等；共 6 个 `run_end`，其 reason 是执行错误，并非任务成功事件。未发现独立定位任务完成的成功事件，故不能将 run_end、human_end、阶段切换或最终 return_stem 提示词当成成功时间戳。
- `quality.execution.recorder_closed` 是录制关闭凭据；`run_summary.recording.json.status/error` 是采集状态的重要证据。执行 FAILED 与录制 FAILED 必须分开。6 条执行 incident 中，5 条明确 recording COMPLETE，另 1 条有关闭记录及 run_end，但没有采集失败记录。
- `task-final.execution_state=FAULT` 在 85 条中出现，包括原本 12 条明确 completed；源码中异常/中断收尾也可产生 FAULT，不能单凭此字段否定人工确认的任务成功。
- 25 条历史来源中 episode 结束时间比 metadata 的末时刻晚 0.083275–4.460031ms。两种原值均保留，导出轨迹仍在二者覆盖范围内；未擅自对齐、覆盖或归零偏差。
- 少数清洗后末帧距原录制末时较远，包括 B/episode68 约 62.037s、B/episode144 约 200.420s、B/episode146 约 109.999s。新索引显式保存 `recording_end_gap_ns`，末行只是清洗轨迹终点代理。不能把最后保留行时间当作精确完成时延，也不能把裁掉的尾段当成零耗时。有效末行的 `source_timestamp`、原录制结束时间和两者差值分别保留，训练端按统一口径处理；本次不继续定位成功瞬间或重建尾段。

## 剩余 10 条具体缺什么

| 正式来源 | Episode UID | 已有证据 | 尚缺的证据 |
|---|---|---|---|
| 20261125/A/episode1 | 18a05956d00d5fdc9752120b0633105a | 成功已确认；迁移数据及起止时间可追溯 | 原始停止/关闭凭据；或能把成功状态关联到录制末端的源帧/时间戳。迁移后的 MCAP 文件完整不能代替历史停止原因。 |
| 20261125/A/episode2 | 583bdaeabf60558a8a1a83010dfb699c | 同上 | 同上 |
| B/episode104 | fb20918f0f2a476dbc430da4821301a1 | 成功已确认；encoding queue overflow，recording FAILED | 能证明成功状态已进入溢出前录制的成功帧/时间戳，及未丢失成功尾段的证据；若尾段丢失，需要对应尾段或终态观测。 |
| B/episode107 | 1c37efa0cfeb44df9bd8b7579e680feb | 成功已确认；MCAP 达 10GB 限制，recording FAILED | 成功是否发生在停止记录之前及成功尾部是否保留的帧/时间证据。 |
| B/episode122 | 311cfd1287544ad9819724be0828ef3f | 成功已确认；左臂反馈 stale，recording FAILED | stale/停止之前已记录成功终态的证据；必要时补对应原始尾段。 |
| B/episode127 | b6933c903fc3470d95ba312e2f081741 | 成功已确认；多源 stale、dispatch deadline，recording FAILED | 故障与成功先后顺序的时间证据，以及成功终态是否保留。 |
| A/episode161 | 019a28f0959c47bd980a7b0248b87de4 | 成功已确认；encoding queue overflow，recording FAILED | 溢出前已记录成功状态的帧/时间戳及尾段覆盖证据。 |
| B/episode141 | ca6392d494ca426f8042bec71b219bd8 | 同上 | 同上 |
| B/episode156 | ba1f27d560104a14b1506b49e2e309c9 | 成功已确认；触觉源 stale，recording FAILED | 触觉故障前成功状态已记录、或故障不影响成功尾部图像/状态覆盖的定位证据。 |
| B/episode210 | 4f57a17d9b854096b7851cd98f7d094d | 成功已确认；encoding queue overflow，recording FAILED | 溢出前已记录成功状态及尾段完整覆盖的帧/时间证据。 |

完整日期、正式源路径、各时间戳、事件、源 SHA、上一版状态和逐条 missing_evidence 见 `value/terminal_review.json`；未确定子集见 `value/unresolved_data.json`。这里缺的是终态与录制末端的关联证据，不是再次要求确认任务是否成功。

## 独立索引交付与使用限制

28 新版：

```text
/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/local01/v2-terminal-20261208
```

保留 v1 原样，新增 v2；原始 MCAP、normal/full、BC、RECAP 不动，Local01 标签、候选、掩码、图像/动作引用均不变，无视频复制。v2 在 Value 表中仅修改末行 4 个结束字段，并增加：

- `terminal_source_timestamp`：可确认时的原始录制结束时间；不是精确任务完成时间。
- `terminal_row_is_proxy`、`terminal_row_basis`：明确最后保留行是清洗后终点代理。
- `recording_end_gap_ns`：末个保留帧至录制末端的时间差。
- `exact_task_completion_timestamp_known`：本批均 false，未捏造精确成功时间。

Episode 汇总保留原 ending、执行 incident、采集失败、上一版本状态与此次逐条依据。`value/coverage.json` 更新为 130 confirmed/10 pending。scalar_reward、return_target 仍全部 null，奖励权重、折扣、归一化、bin 范围未设置。时间奖励应按明确的原始时钟口径处理缺口与尾段，不能拿紧凑行号直接代替原始耗时。

`convest.local01.terminal_review.review_terminal` 做纯证据判断；`python -m convest.local01.terminal_review --view V1 --audit AUDIT --output NEW --code-identity IDENTITY` 在源 SHA/时钟与覆盖验证后生成新版本并验 manifest，拒绝覆盖旧版。基础 build 保持 v1 的保守初始判断；有完整复核证据后再应用独立审查，不能对新批次无条件套用本批“140 条均成功”的确认。

本次仅数据审查、索引修正和必要契约验收；不训练、不对比算法、不修改奖励配置。
