# RECAP 可配置 LeRobot 数据生成

当前正式 Local 数据已升级为标准 LeRobot v2.1，并原位替换原1秒/2秒纯索引目录；旧索引归档，标签语义保持不变。本文的底层标签视图只作审计，不是另一套正式加载方式。

本功能接入现有 DAgger 页面、设置、Manager、Worker 和运行状态，不建立第二套队列。保留原始 MCAP、normal/full、BC、原 Full RECAP 及 Local01 V1；不更改原 Full RECAP 的协议或自动转换默认行为，不训练模型、不建立新 Value Head。

## UI 操作

用已有 `scripts/start_dagger_gui.sh` 打开 `http://127.0.0.1:8770/dagger`。

1. 在“28 · 训练数据”的 RECAP 目标根目录下面展开 **RECAP 数据生成配置**。
2. 选择评价模式。默认仍为 **Full Episode RECAP**；它从已发布的对应 Full RECAP 继承现有标签、mask、horizon、reward_type/terminal 等原有字段，不重新判定奖励或终止。选择 **Local Intervention RECAP** 则复用 Local01 的按部位弱反馈。
3. Local 模式选择 **1.0 秒 / 2.0 秒 / 自定义**。Local 默认窗口为 2.0 秒；30Hz 显示上限 60 帧，实际可以因有效性、源时间缺口、接管、标签、阶段和控制权边界而缩短。自定义时间必须为有限正数。
4. 检查“28 上已有 normal/full 来源根目录”和“RECAP 目标根目录”（统一存放Full与Local）。在高级“来源索引与执行环境”中可选择本批已校验的 native action clock catalog 和已有 numpy/pyarrow 的 Python 环境。
5. 点击 **从已有 normal/full 生成 RECAP 数据**。此按钮自动保存本次统一配置、生成任务 spec 并通过现有 Worker 执行；无需先运行“开始自动处理”，无需重新取回 MCAP。旧转换任务运行时禁止并发提交。
6. 生成状态与最终路径显示在按钮下方。再次提交完全相同的标签配置、来源身份和生成代码时校验并复用已有输出；配置、来源身份或生成代码改变时创建新版本，不覆盖旧版。“完成当前标签任务后停止”只请求当前任务收尾，不丢弃正在写入的版本。

原“高级设置”的 `pre_takeover_s=1.0` 和 `follow_trim_s=0.3` 仍是旧转换配置，不被 Local 的 2 秒选项覆盖。新操作只用于已转换数据的标签视图；原“开始自动处理”继续走原转换流程。项目使用 Local 2 秒时需点击新的标签生成按钮，不应把旧转换窗口改成 2 秒重跑。

## 输出与配置绑定

当前项目默认路径：

```text
normal/full来源： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/full
动作时钟catalog： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/.local01-build-20261208/native-catalog.json.gz
标签输出根目录： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/RECAP

Local: RECAP/local/2.0s/vN-YYYYMMDD/
Full:  RECAP/views/full_episode/vN-YYYYMMDD/
```

配置由 `convest.local01.config` 统一校验，保存为 DAgger settings 中的 `recap_generation`，同一对象写入 `runs/<任务ID>/spec.json`。HTTP `POST /api/dagger/recap-generate` 调用现有 Manager，启动 `convest.dagger.worker --spec ... --recap-view`；Worker 通过既有训练服务器 SSH 设置在 28 上运行隔离的代码 ZIP，不安装环境、不改服务器工程。现有运行目录保留 `runtime.json/progress.json/worker.log/recap-request.json/recap-result.json`，不会恢复已完成的历史转换队列。

`meta/generation.json` 与 `manifest.json.generation` 记录评价模式、负窗口、正反馈定义、Horizon、配置路径、来源 manifest 身份、catalog SHA、生成指纹、Git 提交及源码树 SHA/逐文件 SHA。所有输出文件 SHA 再由 `_SUCCESS` 绑定。生成指纹采用实际源码树而不是只看提交号，文档提交不触发同代码重复生成。原有未显式配置的 Local01 build 仍使用冻结来源窗口，不改变 V1 规则或产物。

## Local 规则与读取

Local 直接调用现有 `local01.events.analyse`；只增加可选 `negative_window_s` 显式参数，未传入时沿用原 provenance/load_plan。实际接管部位从 ownership 和事件 ID/时间重建，不能仅依赖 sides。负候选只位于对应事件、部位的接管前连续 POLICY 段，正候选仍使用有效人工区间、认可原因、既有0.3秒起始裁剪、原 Action Mask/Horizon、命令时钟与图像有效性检查。catalog 必须与来源一致并保留现有0.3秒裁剪契约，不为扩窗放宽原有效性规则。

`0=Negative`、`1=Positive`、`null/known=false=Unknown`，均保留行为弱候选来源。不同窗口只是生成配置，不是效果对比。没有将原反馈0映射为负反馈。

Local 标准 LeRobot 目录同时保留 V1 审计文件：

```text
data/chunk-000/episode_*.parquet
videos/chunk-000/<video_key>/episode_*.mp4  # 链接原视频
meta/{info.json,episodes.jsonl,tasks.jsonl,episodes_stats.jsonl,stats.json}
events/intervention_index.parquet
events/unresolved_events.json
samples/local01_labels.parquet
samples/local01_candidates.parquet
value/episode_value_index.parquet
value/{coverage,episodes,unresolved_data,reward_configuration}.json
lineage/{source_mapping,source_snapshot}.json
meta/{info,protocol,event_statistics,generation}.json
manifest.json
_SUCCESS
```

当前 Local 输出统一为标准 **LeRobot v2.1**。视频以标准 `videos/` 路径下的源文件符号链接复用，不复制或重编码；数值 Parquet 沿用每帧原状态、动作、时间戳，只统一全局 Episode/task 索引并加入监督列，不重新清洗或采样。原标签视图的 events/samples/value/lineage 作为审计记录保留。完整 Value 证据结构和标签语义不变，不扩展终止审查、奖励规则或 bins。

正式训练读取入口为 `/home/user/tomato-openpi` 的 `franka-sharpa-recap` 中的 **标准 LeRobotDataset → OpenPI create_torch_data_loader**。下例直接使用既有加载流程：

```python
from pathlib import Path
from openpi.models.pi0_config import Pi0Config
from openpi.training.config import LeRobotDatasetSpec
from openpi.training.local_recap import LocalRecapDataConfig
from openpi.training.data_loader import create_torch_data_loader

# model 示例沿用分支 recap/model.example.json 的规格，单整体Value Head不变。
model = Pi0Config(pi05=True, action_dim=58, action_horizon=50,
                 max_token_len=256, image_keys=("base_0_rgb", "left_wrist_0_rgb",
                                               "right_wrist_0_rgb", "interaction_0_rgb"))
factory = LocalRecapDataConfig(repo_id="local/tomato-recap", extra_delta_transform=True,
    lerobot_datasets=(LeRobotDatasetSpec("local/tomato-recap", root=view_path),))
data = factory.create(Path("assets"), model)
loader = create_torch_data_loader(data, model, 50, 32, num_batches=1,
    num_workers=0, shuffle=True, skip_norm_stats=True)  # 仅加载验收；正式训练沿用已有归一化资产
batch = next(iter(loader))
observation, actions, loss_weight, action_weight = batch
quality = batch.recap_supervision
# quality["quality_label"], quality["quality_known"]: (B,) 整体标量目标与known
# actions / action_weight: (B,50,58)
```

不要再为 Local 维护独立的数据加载器。使用 `openpi.training.local_recap.LocalRecapDataConfig`，它只是现有标准 Loader 的字段配置与监督透传：开启 `recap_local=True`，标准 LeRobot 生成 action 时间窗，现有变换处理图像、状态、语言与动作；现有四元 Batch `(observation, actions, loss_weight, action_weight)` 不变，整体监督从 `batch.recap_supervision` 取得。Full 标签视图仍保留原 `recap.*` 等标签和来源，不使用Local扩窗。

本功能只完成数据生成和可读取接口。Advantage Prompt、Masked Flow Matching 与采样适配由训练分支后续接入；本次没有更改现有训练方法或启动训练。

## 本项目正式 2 秒数据

已通过实际 UI 提交及既有 Worker 完成生成，正式输入路径：

```text
/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/RECAP/local/2.0s/v1-20261209
```

140 条完整轨迹、626,481 帧、393 次接管；336 个同部位正负成对候选事件。有效正候选 130,210 个去重时间步 / 260,420 个部位样本；有效负候选 19,962 个去重时间步 / 40,762 个部位样本。393 个事件均记录 `pre_takeover_s=2.0`，共 301,182 个已知候选部位样本。负窗口上限 60 帧，Action Chunk 仍为 50×58；不是把所有窗口都强制填满。

原局部标签生成代码版本 `4848826` 和标签配置保留在 `meta/generation.json`；格式转换与原整体归并函数的代码SHA记录在 `processing/format_conversion.json`。原Full RECAP和normal/full不变。


## 统一目录与界面布局

RECAP 配置位于右侧“28 · 训练数据”的 RECAP 目标根目录下，Local 标签输出直接使用同一个根目录，不再重复填写标签输出根。页面下方依次为“录制与处理记录”“已封包记录与训练指令”“处理日志”，均可折叠，日志增加白色卡片底。

```text
RECAP/
├── 20261125/ ... 20261204/       原有Full RECAP日期目录，不动
├── local/
│   ├── 1.0s/v1-20261208/        原Local01 V1，完整保留
│   └── 2.0s/v1-20261209/ 当前正式2秒版
├── views/full_episode/          今后生成的Full标签引用视图
├── catalog.json                当前视图位置、窗口、manifest SHA与正式输入
└── .code/                      隔离生成代码缓存
```

现有两份局部视图通过同文件系统 rename 整理，逐文件 inode/size/mtime/ctime 和 manifest SHA 保持一致，没有重新生成或复制数据。旧顶层 local01、recap_views 空目录已移除。normal/full、BC、原Full RECAP日期目录不动，视频/动作引用继续指向原normal/full。

不可变导出 metadata 中的生成时 output/config 路径作为历史来源保留，不为搬家改写校验和；当前路径以 `RECAP/catalog.json` 为准。GUI已完成任务结果和正式输入记录更新为新路径。正式读取统一使用标准LeRobot/OpenPI入口，旧read_chunk仅对历史索引备份开放。


## LeRobot统一协议升级

两个正式目录已升级为LeRobot v2.1，路径保持不变；旧纯标签视图归档在 `RECAP/.format-upgrade-20261209/legacy-index/`，不作为正式入口。后续UI生成的1秒、2秒和自定义窗口均自动输出同一标准格式。

| 字段 | 每帧形状 | 含义 |
|---|---|---|
| `quality_label` | 标量float32 | 整体0/1；Unknown为NaN |
| `quality_known` / `quality_conflict` | 标量bool | 是否监督整体质量、是否原反馈冲突 |
| `recap.local01_condition` / `recap.local01_known` | 4 | 原部位反馈溯源；Unknown编码-1且known=false，不是四个Value目标 |
| `recap.action_mask` | 58 | 原Local有效动作维度 |
| `recap.max_horizon` | 4 | 原各动作部位有效Horizon；只用于58D动作监督边界 |
| `observation.state` / `action` | 58 | 未重采样的原始向量 |
| `source_timestamp_ns` | int64标量 | 精确保留源纳秒时钟，不转为低精度模型输入 |
| `observation.image_available` | 4 | 从原图像审计读取的实际相机/ROI有效性 |

整体归并直接复用 `openpi.training.recap.global_feedback` 的实现：已知同号只计一帧，不按部位重复计权；混合正负则known=false。正式Batch的监督payload只提供整体质量、动作掩码/Horizon及可回查的帧号；不将原部位反馈、ownership、接管ID作为Value输入。无新增部位级模型、Value Head参数或Reward/Return计算。

视频为标准目录下的源视频链接，依赖同一共享存储中的normal/full；不搬走源数据。数值Parquet为合并监督列必须重新写入，但向量与源时间戳逐帧一致；原来的不统一Full奖励辅助列不做猜测补值，仍可从来源及value审计索引追溯。

加载验收使用CPU、标准LeRobot原生解码及OpenPI Batch；不加载模型权重、不运行优化器、不启动训练。加载检查显式跳过归一化统计，正式训练仍按原方案使用已有归一化资产。

版本目录统一使用 `vN-YYYYMMDD`，日期按北京时间。同一模式/窗口当日新配置递增N；已有相同生成指纹则复用原目录，不因日期变化重复生成。分配版本与发布受同一文件锁保护，不覆盖旧版本。配置/来源/源码指纹继续保存在meta/generation.json和manifest中。2026-12-09两秒正式目录仅原地重命名为v1-20261209，数据文件和manifest不变，当前位置由catalog.json记录。
