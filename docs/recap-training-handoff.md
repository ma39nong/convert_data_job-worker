# RECAP 训练端接入：critic、回报与连续 advantage

本节是训练端开发交接约定，不改变当前清洗、采样、封包、上传或删除逻辑，也不表示 critic/VLA 训练已经实现。当前清洗端只生成数据和标记；critic 训练、价值推理、奖励参数及 advantage 计算由训练端承担。使用完整的 `reason-recap-v2` RECAP 包作为轨迹输入，不能用按原因裁出的 BC 包替代完整轨迹。

**处理端标注来源补充**

采集 `stage`／`prompt` 未经独立复核，不可当作正确阶段真值。新包请同时读取 `dagger.training_stage_id`、`dagger.training_stage_known` 与 `dagger.prompt_source`，并结合来源上下文的 `reason_stage_map`／`prompt_mode`；这些是可配置训练目标，仍不代表逐帧人工语义复核。整任务模式允许没有阶段，索引0保持未知。默认F01～F03对应harvest，可按配置改动或增加原因，不应在训练适配器硬编码；F04继续不训练。数值原因ID采用采集编码的F后两位编号（例如F05为5），以包内protocol登记为准。批次与相应来源中的原始指令和原因保留。

**数据入口与已有字段**

先读取 `meta/info.json`、`meta/platform_protocol.json`、`meta/episodes.jsonl`、`meta/tasks.jsonl` 与 `processing/lineage.json`，确认 `variant=RECAP`、`selection_profile=reason-recap-v2`、实际 fps 和来源绑定。历史包缺少这些字段时走独立适配，不将旧“只存有效片段”的 RECAP 当作完整轨迹。按包内清单校验完整性后读取 Parquet 与视频。

| 字段或文件 | 当前保存的含义 | 训练端用途 |
|---|---|---|
| `observation.images.*`、`observation.state`、`action` | 对齐后的图像、58维状态及58维绝对关节位置动作；部位顺序为左臂7、左手22、右臂7、右手22 | critic 的观测输入及策略动作监督；维数和顺序以包内协议为准 |
| `task_index`、`meta/tasks.jsonl`、`coarse_stage_index` | 当前任务/阶段对应的 Prompt 和阶段索引 | 匹配语言条件；粗阶段 Prompt 不自动等于整任务成功目标 |
| `processing/episode_*.json` 的 `source_episode_uid`、`parent_episode_index`、`parent_rows` | 原始录制身份及到 normal 的行映射 | 跨物理文件恢复同一录制、去重、划分训练/验证集 |
| 同一来源记录中的 `context_ref` | 指向包内 `processing/sources/<uid>.json` | 独立读取原始 `episode` 元数据和完整 `control` 上下文，不依赖本机绝对路径 |
| 上述来源上下文的 `episode` | 保留实际存在的任务描述/ID、结果、结束原因、采集策略来源等；原包未提供的项仍可能为空 | 取整任务语言、结果、策略/checkpoint 来源；不凭文件夹、封包号或 UID 猜缺失值 |
| `source_timestamp_ns` | 原始采集纳秒时间 | 检查真实时间差、缺口、删段及终点覆盖范围 |
| `timestamp`、`frame_index`、`episode_index` | 每个物理文件内从零开始的固定频率时钟与编号 | 定位视频/数值；不能直接作为跨文件整任务时钟或录制身份 |
| `recap.trajectory_index` | 同一源录制在完整清洗后 RECAP 中的连续行号，跨物理文件累计 | 按 UID 恢复保留行顺序；行号连续不证明原始时间连续 |
| `dagger.steps_to_end` | 距最后保留行的剩余有效步数，跨物理文件计算 | 已清洗时钟的回报目标辅助；不是原始剩余秒数 |
| `recap.is_terminal` | 导出器在同一源录制最后保留行设为 true，而非每个物理文件末尾 | 候选终点；须结合原始结果/结束原因与末尾覆盖判断真实终止还是截断 |
| `recap.reward_type` | `0`普通过程步、`1`成功终点、`2`失败终点、`3`未知结果终点 | 奖励事件枚举，数值本身不是实际 reward；未知结果的中间行仍可为0 |
| `recap.result_known` | 整条源录制是否明确评价为 success/failure | 结果未知时不生成成功/失败 Monte Carlo 目标，不能把 unknown 当失败 |
| `dagger.ownership` | 四个部位控制归属：0保持/无有效控制、1策略、2人工 | 区分人工和策略来源；不据此单独判定整帧好坏 |
| `dagger.control_state` | `0`策略、`1`保持、`2`人工、`3`恢复等待 | 结合部位掩码识别有效监督 |
| `dagger.intervention_id`、`dagger.reason_id`、来源 `reason_annotations` | 接管身份、原因码及原字符串；reason_id为0未知、1 F01、2 F02、3 F03、4 F04 | 保留纠偏归属；接管ID与源UID共同标识，不全局单独用接管ID |
| `dagger.feedback`、`dagger.feedback_known` | 每帧四部位的-1/0/+1反馈及已知标记；0为未标注 | 仅辅助标签，不直接当 reward、成功概率、价值或 advantage |
| `dagger.action_mask`、`dagger.action_weight` | 每帧58维动作是否参与监督及其权重 | actor 动作损失使用；0/1掩码或既有权重不是critic评分 |
| `dagger.max_horizon`、`dagger.boundary` | 四部位可用动作窗口和阶段/接管上下文边界 | 防止动作chunk跨无效区间、接管/阶段边界及物理片段末尾 |
| `recap.value_mask` | 当前 critic 行级使用标记；禁用F04及未知结果 | 与训练端时间/终点有效性共同使用，不能用actor掩码完全替代 |
| `recap.advantage_ready` | 当前导出始终为false | 明确未提供模型估计；由训练端另存真实critic推理结果及有效掩码 |

`meta/dagger_masked_stats.json` 是动作监督掩码下的统计；critic 如果观察所有保留状态，应明确选择合适的状态归一化统计，不能不加区分复用 actor 筛选后的状态统计。来源上下文中缺少整任务描述或策略版本时，可以在训练数据目录清单中显式绑定已有真实信息，不向原包写入猜测；这些不是新增采集填写要求。

**时间计算：先选择口径，再计算回报**

- **清洗后有效动作时钟**：按同一 UID 的保留行计步，每步时长为 `1/fps`。已删除静止不计耗时；当前 `steps_to_end` 使用此口径。它评价剩余有效过程，不能声称同时惩罚了被删掉的等待时间。不同fps的步数不可直接比较；可统一训练采样率，或在训练端按秒统一过程代价及归一化尺度。
- **原始实际经过时间**：使用 `source_timestamp_ns`、来源控制事件及202完整母本，计入真实等待/停顿。相邻保留帧时间差可能包含静止删段，也可能是采集缺失，不能把两者一律视作已知动作转移。仅在确定删段来源/持续时间和终点覆盖后累计实际时长；无法确定时保留时间目标无效标记，或从母本重建。现有RECAP不包含已删除区间的逐帧观测，不能仅靠插值恢复其真实动作。

训练端将所选时间口径、fps、过程代价单位、`C_fail`、归一化尺度、lookahead时长/步数和任务分组规则写入训练配置及产物版本，不静默修改数据包。用户无需为此逐条补填采集轮次、场景或时限。

**断点、动作窗口与价值轨迹分开处理**

1. 先按 `(source_episode_uid, recap.trajectory_index)` 恢复同一录制。封包号、A/B/D类别、物理 `episode_index` 都不是任务身份；不同UID绝不拼成一条轨迹。同一UID的片段应分在同一训练/验证集合，避免数据泄漏。
2. 使用原时间差、来源映射、物理片段、控制事件及 `dagger.boundary` 识别边界。动作chunk遵守每部位 `max_horizon`、`action_mask` 和物理文件末尾，不跨静止删口或缺帧拼动作。
3. 阶段改变、人工接管、普通文件切分不自动代表任务结束。只因存储切片且原时间连续的边界，可在确认同UID及转移有效后为critic恢复连续性；人工/策略归属仍保留。critic由混合人工和历史策略数据训练时，对应的是该数据混合行为的价值，不能宣称是纯自主策略价值。
4. 对真正缺失/无法解释的时间缺口，不跨口计算完整n-step target；改用明确的有效短窗口或屏蔽该target。静止删段若采用清洗后时钟连接，必须显式声明为压缩轨迹转移，不冒充原始相邻时刻，并保留删口标记；原始时间目标须另有可信时长与转移定义。
5. F04不参与actor或critic监督。训练端还应单独构造target有效掩码：不能仅因起始帧 `value_mask=true` 就让n-step窗口或MC目标无说明地穿过F04、缺失结果或不可解释断点。可选屏蔽受影响目标，或明确设计带掩码的目标；F04禁用不等于把它伪装成任务终点，也不能直接删行后无缝拼接。

**终点：导出末行与环境终止不能混为一谈**

当前 `recap.is_terminal` 标识“最后保留行”。若原始任务成功/失败后还有末尾静止被清除，最后保留行可能早于真实结束；若因视频/数值不可用丢失尾部，也可能未覆盖终局。训练适配器须结合 `task_result`、`end_reason`、来源控制/停止事件及完整母本判断：

- 确认真实任务终止且末尾覆盖有效时，每条录制只应用一次成功/失败终点奖励，终止后的bootstrap取0。采用清洗后时钟时可将已确认的终局结果挂到最后保留状态，明确记录该投影；采用原始时钟时还须计入已确认的尾部持续时间。
- 只是存储分片末尾，不额外发终点奖励、不重新计算任务成败、不将剩余步数归零。
- 未知结果、缺失尾部、仅人为截断且没有明确结果时，不能补成失败或成功。将 `terminated` 与 `truncated/terminal_valid` 区分保存在训练侧索引中；是否bootstrap取决于有没有可信后继状态和所用算法，不能一律归零。原包有明确失败评价时，也须保留实际结束原因。

**回报、连续价值与 advantage 的训练端计算**

论文依据：[RECAP IV-A/IV-B](https://arxiv.org/html/2511.14759v1#S4)、[V-C式(5)](https://arxiv.org/html/2511.14759v1#S5.SS3)、[附录A-F](https://arxiv.org/html/2511.14759v1#A1.SS6)。论文奖励为过程步-1、成功终点0、失败终点 `-C_fail`，不折扣的MC回报作为价值监督；`C_fail`和任务尺度在训练端显式指定，当前没有固定失败惩罚。按剩余有效步数k计算时，成功回报为 `-k`，失败为 `-k-C_fail`；如果换成秒或其他归一化，奖励、价值和advantage必须使用一致单位，不能只缩放其中一项。

critic可采用论文的201档回报分布，用MC目标训练，再将各档概率乘对应值并求和得到连续 `V(s, task)`。这是回报分布，不是空间距离，也不直接等于成功概率。档位范围须覆盖所选时间/失败代价的归一化回报，不能未经定义就将失败目标裁进固定区间。

得到实际critic预测后，按有效同轨迹窗口计算：

```text
A_t = sum(r_t ... r_(t+n-1)) + V(s_(t+n)) - V(s_t)
```

真实终止时后继项为0；截断、删口和不完整窗口按前述规则处理。论文后训练lookahead为50步；我们的10/20/30Hz下50步分别代表5/2.5/约1.67秒，因此训练配置应明确统一时间跨度或统一采样率，不盲目把所有档位固定为同一物理跨度。最终连续advantage可按任务阈值生成策略正/负条件；专家纠偏正条件依赖可信人工纠偏假设。我们的接管前窗口负反馈是任务适配，不是论文critic估计，不能直接覆盖连续advantage；未标注0也不能直接当负条件。

现有 `src/convest/dagger/purpose_rules.py` 中 `monte_carlo_targets`、`n_step_advantage` 只是数值辅助函数，不是已完成的训练适配器：调用者必须先准备有正确终止语义、单位和有效窗口的数据。尤其 `n_step_advantage` 只根据传入录制ID限制跨轨迹，并将序列/ID末尾视为终止，未独立处理清洗断口、truncation、F04、不同fps和显式terminal_valid；不可将任意片段/mini-batch直接传入当完整轨迹计算。训练端需封装或扩展它，本轮不改清洗端代码。

训练输出的critic版本、数据包指纹、时间口径、目标/advantage有效掩码及评分应另存训练产物，不回写202母本、已封存RECAP或原始评价。

**训练适配验收用例（待训练端实现）**

- 同一录制分成多个文件，回报与完整拼接后的等价轨迹一致，只有一次真实终点；不同UID不互相bootstrap。
- 成功/失败奖励单位一致；unknown不生成成败目标；截断和真实失败可区分；缺失尾部不把最后可见状态强标为完成。
- 10/20/30Hz对同一物理时长使用一致时间口径，lookahead及失败代价可追溯；静止删段与未知缺帧分别处理。
- 动作chunk不跨无效边界；F04与无效critic窗口不参与相应loss；`feedback=0`不作负标签。
- `advantage`需要真实critic预测，连续值、二值条件、人工反馈和reward四者分开保存；数据文件保持原样。
