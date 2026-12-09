# RECAP 可配置标签视图

本功能接入现有 DAgger 页面、设置、Manager、Worker 和运行状态，不建立第二套队列。保留原始 MCAP、normal/full、BC、原 Full RECAP 及 Local01 V1；不更改原 Full RECAP 的协议或自动转换默认行为，不训练模型、不建立新 Value Head。

## UI 操作

用已有 `scripts/start_dagger_gui.sh` 打开 `http://127.0.0.1:8770/dagger`。

1. 在“28 · 训练数据”的 RECAP 目标根目录下面展开 **RECAP 数据生成配置**。
2. 选择评价模式。默认仍为 **Full Episode RECAP**；它从已发布的对应 Full RECAP 继承现有标签、mask、horizon、reward_type/terminal 等原有字段，不重新判定奖励或终止。选择 **Local Intervention RECAP** 则复用 Local01 的按部位弱反馈。
3. Local 模式选择 **1.0 秒 / 2.0 秒 / 自定义**。Local 默认窗口为 2.0 秒；30Hz 显示上限 60 帧，实际可以因有效性、源时间缺口、接管、标签、阶段和控制权边界而缩短。自定义时间必须为有限正数。
4. 检查“28 上已有 normal/full 来源根目录”和“RECAP 目标根目录”（统一存放Full与Local）。在高级“来源索引与执行环境”中可选择本批已校验的 native action clock catalog 和已有 numpy/pyarrow 的 Python 环境。
5. 点击 **从已有 normal/full 生成标签视图**。此按钮自动保存本次统一配置、生成任务 spec 并通过现有 Worker 执行；无需先运行“开始自动处理”，无需重新取回 MCAP。旧转换任务运行时禁止并发提交。
6. 生成状态与最终路径显示在按钮下方。再次提交完全相同的标签配置、来源身份和生成代码时校验并复用已有输出；配置、来源身份或生成代码改变时创建新版本，不覆盖旧版。“完成当前标签任务后停止”只请求当前任务收尾，不丢弃正在写入的版本。

原“高级设置”的 `pre_takeover_s=1.0` 和 `follow_trim_s=0.3` 仍是旧转换配置，不被 Local 的 2 秒选项覆盖。新操作只用于已转换数据的标签视图；原“开始自动处理”继续走原转换流程。项目使用 Local 2 秒时需点击新的标签生成按钮，不应把旧转换窗口改成 2 秒重跑。

## 输出与配置绑定

当前项目默认路径：

```text
normal/full来源： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/full
动作时钟catalog： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/.local01-build-20261208/native-catalog.json.gz
标签输出根目录： /mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/RECAP

Local: RECAP/local/2.0s/<生成指纹>/
Full:  RECAP/views/full_episode/<生成指纹>/
```

配置由 `convest.local01.config` 统一校验，保存为 DAgger settings 中的 `recap_generation`，同一对象写入 `runs/<任务ID>/spec.json`。HTTP `POST /api/dagger/recap-generate` 调用现有 Manager，启动 `convest.dagger.worker --spec ... --recap-view`；Worker 通过既有训练服务器 SSH 设置在 28 上运行隔离的代码 ZIP，不安装环境、不改服务器工程。现有运行目录保留 `runtime.json/progress.json/worker.log/recap-request.json/recap-result.json`，不会恢复已完成的历史转换队列。

`meta/generation.json` 与 `manifest.json.generation` 记录评价模式、负窗口、正反馈定义、Horizon、配置路径、来源 manifest 身份、catalog SHA、生成指纹、Git 提交及源码树 SHA/逐文件 SHA。所有输出文件 SHA 再由 `_SUCCESS` 绑定。生成指纹采用实际源码树而不是只看提交号，文档提交不触发同代码重复生成。原有未显式配置的 Local01 build 仍使用冻结来源窗口，不改变 V1 规则或产物。

## Local 规则与读取

Local 直接调用现有 `local01.events.analyse`；只增加可选 `negative_window_s` 显式参数，未传入时沿用原 provenance/load_plan。实际接管部位从 ownership 和事件 ID/时间重建，不能仅依赖 sides。负候选只位于对应事件、部位的接管前连续 POLICY 段，正候选仍使用有效人工区间、认可原因、既有0.3秒起始裁剪、原 Action Mask/Horizon、命令时钟与图像有效性检查。catalog 必须与来源一致并保留现有0.3秒裁剪契约，不为扩窗放宽原有效性规则。

`0=Negative`、`1=Positive`、`null/known=false=Unknown`，均保留行为弱候选来源。不同窗口只是生成配置，不是效果对比。没有将原反馈0映射为负反馈。

Local 视图结构沿用 V1：

```text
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

图像、状态和动作均引用原 normal/full，无 MP4、state/action 观测载荷副本。Local01 V1 仍在 `RECAP/local/1.0s/v1-20261208`，不改写。完整 Value 索引沿用原冻结数据结构和证据字段，scalar_reward/Return 仍为 null，不在这里扩展终止审查、奖励规则或 bins。

训练端在 `/home/user/tomato-openpi` 的 `franka-sharpa-recap` 中读取本次生成结果路径：

```python
from convest.local01.export import read_chunk
from convest.local01.generation import check_view

check_view(view_path)
item = read_chunk(view_path, sample_index)
# item['sample']: episode_uid / intervention_id / body_part / local01_condition /
#                 label_source / valid_horizon / source_action_mapping ...
# item['state']: (58,)
# item['action']: (50, 58)
# item['action_mask']: (50, 58)，包含该部位和有效horizon
# item['image_references']: 原normal视频路径与对应帧，不复制视频
```

也可直接读 `local01_candidates.parquet` 和 `lineage/source_mapping.json` 实现训练工程自己的适配器；按源 UID 划分数据，不能将 Unknown 当负条件。Full 标签视图的 `value/full_episode_index.parquet` 保留原 `recap.*` 等标签列和观测/状态/动作来源引用，并通过 lineage 关联原视频。Full 模式不使用本地01扩窗，不改旧 Full RECAP 产物。

本功能只完成数据生成和可读取接口。Advantage Prompt、Masked Flow Matching 与采样适配由训练分支后续接入；本次没有更改现有训练方法或启动训练。

## 本项目正式 2 秒数据

已通过实际 UI 提交及既有 Worker 完成生成，正式输入路径：

```text
/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger/RECAP/local/2.0s/af651f91e7d8ecbc84d6
```

140 条完整轨迹、626,481 帧、393 次接管；336 个同部位正负成对候选事件。有效正候选 130,210 个去重时间步 / 260,420 个部位样本；有效负候选 19,962 个去重时间步 / 40,762 个部位样本。393 个事件均记录 `pre_takeover_s=2.0`，共 301,182 个已知候选部位样本。负窗口上限 60 帧，Action Chunk 仍为 50×58；不是把所有窗口都强制填满。

数据生成代码版本 `4848826`，源码树 SHA 和配置以输出 `meta/generation.json` 为准。后续仅界面状态/文档改进不改变生成核心源码树，同配置再次提交会校验复用这一视图。旧 Local01 V1、原 Full RECAP 和 normal/full 均保留。


## 统一目录与界面布局

RECAP 配置位于右侧“28 · 训练数据”的 RECAP 目标根目录下，Local 标签输出直接使用同一个根目录，不再重复填写标签输出根。页面下方依次为“录制与处理记录”“已封包记录与训练指令”“处理日志”，均可折叠，日志增加白色卡片底。

```text
RECAP/
├── 20261125/ ... 20261204/       原有Full RECAP日期目录，不动
├── local/
│   ├── 1.0s/v1-20261208/        原Local01 V1，完整保留
│   └── 2.0s/af651f91e7d8ecbc84d6/ 当前正式2秒版
├── views/full_episode/          今后生成的Full标签引用视图
├── catalog.json                当前视图位置、窗口、manifest SHA与正式输入
└── .code/                      隔离生成代码缓存
```

现有两份局部视图通过同文件系统 rename 整理，逐文件 inode/size/mtime/ctime 和 manifest SHA 保持一致，没有重新生成或复制数据。旧顶层 local01、recap_views 空目录已移除。normal/full、BC、原Full RECAP日期目录不动，视频/动作引用继续指向原normal/full。

不可变导出 metadata 中的生成时 output/config 路径作为历史来源保留，不为搬家改写校验和；当前路径以 `RECAP/catalog.json` 为准。GUI已完成任务结果和正式输入记录更新为新路径。使用新路径调用同一 `read_chunk` 即可，已有视图的manifest验收及实际读取已通过。
